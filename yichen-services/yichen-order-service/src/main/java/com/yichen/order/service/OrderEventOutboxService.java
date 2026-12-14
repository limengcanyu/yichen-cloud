package com.yichen.order.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.yichen.order.dto.OrderEventOutboxItem;
import com.yichen.order.entity.OrderEventOutboxEntity;
import com.yichen.order.mapper.OrderEventOutboxMapper;
import java.time.LocalDateTime;
import java.util.List;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * 订单事件本地消息表（事务性 outbox）的读写。
 *
 * <p>为什么要有它：第七十五轮把发事件挪出请求线程，解决了"Kafka 慢会拖垮下单"，
 * 但队列满时事件会被丢掉——商品销量少算，只能靠对账猜。outbox 把"要发的事件"和
 * "订单已存在"写进同一个数据库事务：事务提交了，事件就一定发得出去（只是可能晚几秒）。
 *
 * <p>所有状态推进都用**条件更新**（{@code WHERE status='PENDING'}），
 * 因为中继任务可能被两个实例同时调度，或者一轮还没跑完下一轮就起来了——
 * 无条件 update 会让"已 SENT"被后来的失败结果覆盖成 DEAD。
 */
@Service
public class OrderEventOutboxService {

    public static final String STATUS_PENDING = "PENDING";
    public static final String STATUS_SENT = "SENT";
    public static final String STATUS_DEAD = "DEAD";

    private final OrderEventOutboxMapper outboxMapper;

    public OrderEventOutboxService(OrderEventOutboxMapper outboxMapper) {
        this.outboxMapper = outboxMapper;
    }

    /**
     * 写一条待投递事件。**必须调用方已经在事务里**（与落单同事务），
     * 所以这里不自己开 {@code @Transactional}——嵌套开一个 REQUIRED 只是空转，
     * 但如果有人从没有事务的地方调，就会变成"单没落、事件落了"，比丢事件更难查。
     */
    public void enqueue(String eventId, String topic, String bizKey, String payload) {
        OrderEventOutboxEntity entity = new OrderEventOutboxEntity();
        entity.setEventId(eventId);
        entity.setTopic(topic);
        entity.setBizKey(bizKey);
        entity.setPayload(payload);
        entity.setStatus(STATUS_PENDING);
        entity.setAttempts(0);
        entity.setNextRetryTime(LocalDateTime.now());
        outboxMapper.insert(entity);
    }

    /** 到点该投递的一批，按 id 正序（先落单的先发，同单事件天然有序） */
    public List<OrderEventOutboxEntity> findDue(int limit) {
        return outboxMapper.selectList(new LambdaQueryWrapper<OrderEventOutboxEntity>()
                .eq(OrderEventOutboxEntity::getStatus, STATUS_PENDING)
                .le(OrderEventOutboxEntity::getNextRetryTime, LocalDateTime.now())
                .orderByAsc(OrderEventOutboxEntity::getId)
                .last("limit " + limit));
    }

    /** 投递成功。条件更新：只有还停在 PENDING 的才改，返回 false 说明别人先改了（重复投递的正常现象） */
    @Transactional(rollbackFor = Exception.class)
    public boolean markSent(Long id) {
        return outboxMapper.update(
                        null,
                        new LambdaUpdateWrapper<OrderEventOutboxEntity>()
                                .eq(OrderEventOutboxEntity::getId, id)
                                .eq(OrderEventOutboxEntity::getStatus, STATUS_PENDING)
                                .set(OrderEventOutboxEntity::getStatus, STATUS_SENT))
                > 0;
    }

    /**
     * 投递失败：记次数、记原因、算下次时间；{@code dead=true} 时直接转 DEAD 交给人工。
     *
     * <p>{@code last_error} 截到 500 字——它是 VARCHAR(500)，超长会让整条 update 抛异常，
     * 那样这条事件就永远卡在 PENDING 上，每轮都重试、每轮都写不进去。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean markFailed(Long id, int attempts, LocalDateTime nextRetry, String error, boolean dead) {
        String truncated = error == null ? null : (error.length() > 500 ? error.substring(0, 500) : error);
        return outboxMapper.update(
                        null,
                        new LambdaUpdateWrapper<OrderEventOutboxEntity>()
                                .eq(OrderEventOutboxEntity::getId, id)
                                .eq(OrderEventOutboxEntity::getStatus, STATUS_PENDING)
                                .set(OrderEventOutboxEntity::getStatus, dead ? STATUS_DEAD : STATUS_PENDING)
                                .set(OrderEventOutboxEntity::getAttempts, attempts)
                                .set(OrderEventOutboxEntity::getNextRetryTime, nextRetry)
                                .set(OrderEventOutboxEntity::getLastError, truncated))
                > 0;
    }

    /** 人工把 DEAD 的事件重新打开：次数归零、立刻可投。和库存回补/退款重开是同一套出口 */
    @Transactional(rollbackFor = Exception.class)
    public int reopenDead(int limit) {
        return outboxMapper.update(
                null,
                new LambdaUpdateWrapper<OrderEventOutboxEntity>()
                        .eq(OrderEventOutboxEntity::getStatus, STATUS_DEAD)
                        .set(OrderEventOutboxEntity::getStatus, STATUS_PENDING)
                        .set(OrderEventOutboxEntity::getAttempts, 0)
                        .set(OrderEventOutboxEntity::getNextRetryTime, LocalDateTime.now())
                        .last("limit " + limit));
    }

    /** 重试用尽、只能人工处理的事件 */
    public List<OrderEventOutboxEntity> findDead(int limit) {
        return outboxMapper.selectList(new LambdaQueryWrapper<OrderEventOutboxEntity>()
                .eq(OrderEventOutboxEntity::getStatus, STATUS_DEAD)
                .orderByAsc(OrderEventOutboxEntity::getId)
                .last("limit " + limit));
    }

    /** 给内部接口用：把实体转成不含 payload 的视图 */
    public List<OrderEventOutboxItem> findDeadViews(int limit) {
        return findDead(limit).stream()
                .map(entity -> new OrderEventOutboxItem(
                        entity.getEventId(),
                        entity.getBizKey(),
                        entity.getStatus(),
                        entity.getAttempts(),
                        entity.getLastError(),
                        entity.getNextRetryTime()))
                .toList();
    }

    /**
     * 删掉已经投递成功、且超过保留期的旧事件。
     *
     * <p>outbox 是"发件箱"，不是账本：SENT 的行留着只是为了排查和重放，超过保留期就没有价值了。
     * 不清理的话一单一行，一年就是几百万行——表本身还查得动（`idx_due` 只碰 PENDING），
     * 但备份、迁移、DDL 都会跟着变慢。
     *
     * <p>**只删 SENT**：PENDING 是还没发出去，DEAD 是等人工重开，这两类删掉就是真丢事件。
     *
     * <p>走 mapper 上的原生 {@code DELETE}（见 {@code purgeSentBefore}）：{@code BaseMapper#delete}
     * 会被 {@code @TableLogic} 改写成打标记，行留在表里，清理等于没做。
     */
    public int deleteSentBefore(LocalDateTime cutoff, int limit) {
        return outboxMapper.purgeSentBefore(cutoff, limit);
    }

    public long countByStatus(String status) {
        return outboxMapper.selectCount(
                new LambdaQueryWrapper<OrderEventOutboxEntity>().eq(OrderEventOutboxEntity::getStatus, status));
    }
}
