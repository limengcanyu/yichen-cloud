package com.yichen.inventory.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.InventoryItemRequest;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.inventory.dto.InventoryFlowResponse;
import com.yichen.inventory.dto.InventoryResponse;
import com.yichen.inventory.entity.InventoryEntity;
import com.yichen.inventory.entity.InventoryLogEntity;
import com.yichen.inventory.mapper.InventoryLogMapper;
import com.yichen.inventory.mapper.InventoryMapper;
import java.time.Duration;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/**
 * 库存核心逻辑。
 *
 * <p>并发安全靠数据库的原子条件更新（{@code update ... where available >= ?}），
 * 而不是"先查再改 + 乐观锁重试"：20 个并发抢 5 件时，后者会让绝大多数请求撞上版本冲突，
 * 重试 3 次也抢不到，用户看到的是失败而不是"库存不足"。条件更新由行锁在数据库侧判定，
 * 抢不到的请求直接得到 0 行，语义就是库存不足。
 */
@Service
public class InventoryService {

    private static final Logger log = LoggerFactory.getLogger(InventoryService.class);
    private static final String TYPE_DEDUCT = "DEDUCT";
    private static final String TYPE_ROLLBACK = "ROLLBACK";
    /** 对账回补：订单不存在但扣减流水还在，把库存加回去时记的类型 */
    private static final String TYPE_RECONCILE = "RECONCILE";

    private final InventoryMapper inventoryMapper;
    private final InventoryLogMapper inventoryLogMapper;
    private final RedisCacheHelper cacheHelper;

    public InventoryService(
            InventoryMapper inventoryMapper, InventoryLogMapper inventoryLogMapper, RedisCacheHelper cacheHelper) {
        this.inventoryMapper = inventoryMapper;
        this.inventoryLogMapper = inventoryLogMapper;
        this.cacheHelper = cacheHelper;
    }

    /**
     * 整单扣减：任一商品不足则整单回滚（同一事务内），保证下游不会拿到"部分成功"的结果。
     * 同一订单同一商品只允许一条 DEDUCT 流水，Feign 超时重试时直接跳过，避免重复扣减。
     *
     * <p>入参先归一化：按 productId 聚合重复行（流水以 productId 做幂等键，不聚合就会"扣一行、算多行"），
     * 再按 productId 升序处理。排序是为了固定的加锁顺序——两个订单交叉购买商品 A、B 时，
     * 不加排序会在行锁上互相等待，MySQL 直接抛死锁（应用侧只是 500，看不出原因）。
     */
    @Transactional(rollbackFor = Exception.class)
    public InventoryDeductResponse deduct(InventoryDeductRequest request) {
        List<InventoryItemRequest> items = normalize(request.items());
        for (InventoryItemRequest item : items) {
            if (!tryRecordFlow(request.orderNo(), item, TYPE_DEDUCT)) {
                log.info("库存已扣减，跳过重复请求 orderNo={} productId={}", request.orderNo(), item.productId());
                continue;
            }
            deductOne(item);
        }
        log.info("库存扣减成功 orderNo={} items={}", request.orderNo(), items.size());
        return new InventoryDeductResponse(request.orderNo(), true, "扣减成功");
    }

    /**
     * 回滚：订单服务在下单失败、超时关单、用户取消时调用。
     *
     * <p>幂等由两层保证：先校验该订单确实有 DEDUCT 流水（防伪造回补），
     * 再以 (order_no, product_id, type) 唯一索引拦住重复回补，重复调用不会二次加库存。
     *
     * <p>数量以 DEDUCT 流水为准，不用调用方传的数量：订单明细和历史流水对不上时（明细被改过、
     * 早期数据按别的数量扣的），按请求数量加回去就会凭空多出货。数量不一致记为 adjusted 并告警。
     *
     * <p>没有 DEDUCT 流水说明这件商品根本没扣过（deduct 是"先写流水再扣库存"、同一事务），
     * 跳过才是对的；但必须把跳过数返回给调用方，否则外部只看到 200，无法区分"全补了"和"全跳过"。
     */
    @Transactional(rollbackFor = Exception.class)
    public InventoryRollbackResponse rollback(InventoryDeductRequest request) {
        List<InventoryItemRequest> items = normalize(request.items());
        int released = 0;
        int skipped = 0;
        int adjusted = 0;
        List<Long> skippedProducts = new ArrayList<>();
        List<Long> adjustedProducts = new ArrayList<>();
        for (InventoryItemRequest item : items) {
            InventoryLogEntity deduct = findDeductFlow(request.orderNo(), item.productId());
            if (deduct == null) {
                log.warn("无扣减流水，跳过回滚 orderNo={} productId={}", request.orderNo(), item.productId());
                skipped++;
                skippedProducts.add(item.productId());
                continue;
            }
            int realQuantity = deduct.getQuantity() == null ? item.quantity() : deduct.getQuantity();
            if (realQuantity != item.quantity()) {
                log.warn(
                        "明细数量与扣减流水不一致，按流水回补 orderNo={} productId={} detail={} flow={}",
                        request.orderNo(),
                        item.productId(),
                        item.quantity(),
                        realQuantity);
                adjusted++;
                adjustedProducts.add(item.productId());
            }
            InventoryItemRequest real = new InventoryItemRequest(item.productId(), realQuantity);
            if (!tryRecordFlow(request.orderNo(), real, TYPE_ROLLBACK)) {
                log.info("库存已回滚，跳过重复请求 orderNo={} productId={}", request.orderNo(), item.productId());
                continue;
            }
            increaseOne(real);
            released++;
        }
        log.info(
                "库存回滚完成 orderNo={} released={} skipped={} adjusted={}", request.orderNo(), released, skipped, adjusted);
        return new InventoryRollbackResponse(
                request.orderNo(), released, skipped, adjusted, skippedProducts, adjustedProducts);
    }

    /** 聚合重复商品行 + 固定加锁顺序，见 {@link #deduct} 注释 */
    private List<InventoryItemRequest> normalize(List<InventoryItemRequest> items) {
        Map<Long, Integer> merged = new TreeMap<>();
        for (InventoryItemRequest item : items) {
            merged.merge(item.productId(), item.quantity(), Integer::sum);
        }
        return merged.entrySet().stream()
                .map(entry -> new InventoryItemRequest(entry.getKey(), entry.getValue()))
                .toList();
    }

    public InventoryResponse getByProductId(Long productId) {
        return cacheHelper
                .get(CacheKeys.inventory(productId), InventoryResponse.class)
                .orElseGet(() -> {
                    InventoryEntity inventory = findInventory(productId);
                    InventoryResponse response =
                            new InventoryResponse(productId, inventory.getAvailable(), inventory.getLocked());
                    cacheHelper.set(CacheKeys.inventory(productId), response, Duration.ofMinutes(5));
                    return response;
                });
    }

    /** 按订单号查流水：DEDUCT 与 ROLLBACK 都在，能直接看出这笔单扣了哪些商品、回补了几次 */
    public List<InventoryFlowResponse> findFlows(String orderNo) {
        return inventoryLogMapper
                .selectList(new LambdaQueryWrapper<InventoryLogEntity>()
                        .eq(InventoryLogEntity::getOrderNo, orderNo)
                        .orderByAsc(InventoryLogEntity::getId))
                .stream()
                .map(flow -> new InventoryFlowResponse(
                        flow.getOrderNo(),
                        flow.getProductId(),
                        flow.getQuantity(),
                        flow.getType(),
                        flow.getCreateTime()))
                .toList();
    }

    /**
     * 对账回补：订单已经不存在，但 DEDUCT 流水还留着。
     *
     * <p>场景是跨服务调用超时——order 5 秒放弃并回滚，inventory 的扣减在锁释放后照样提交，
     * 留下一笔"有扣减、无订单"的流水。这里把它抵掉。
     *
     * <p>幂等靠 {@code (order_no, product_id, type='RECONCILE')} 唯一索引：重复调用直接返回 false。
     * 注意必须先写 RECONCILE 流水再改库存，和 deduct 的顺序保持一致——反过来的话，
     * 库存加回去了但流水没写成功，下一轮就会再加一次。
     */
    @Transactional(rollbackFor = Exception.class)
    public boolean reconcileOrphan(String orderNo, Long productId, int quantity) {
        InventoryItemRequest item = new InventoryItemRequest(productId, quantity);
        if (!tryRecordFlow(orderNo, item, TYPE_RECONCILE)) {
            return false;
        }
        increaseOne(item);
        log.warn("对账回补库存 orderNo={} productId={} quantity={}（订单不存在）", orderNo, productId, quantity);
        return true;
    }

    /**
     * 孤儿扣减流水候选：创建超过 {@code minAgeMinutes} 分钟，且还没有对应的 RECONCILE。
     *
     * <p>时间窗口是必须的：刚扣完还没落订单的流水（正常链路中只有毫秒级）不能被当成孤儿，
     * 否则会把正在进行的订单的库存加回去——那就是超卖。
     *
     * <p>按 id 游标翻页，和对账/关单任务同一个套路。
     */
    public List<InventoryLogEntity> findOrphanDeductCandidates(int minAgeMinutes, long cursor, int limit) {
        return inventoryLogMapper.selectList(new LambdaQueryWrapper<InventoryLogEntity>()
                .eq(InventoryLogEntity::getType, TYPE_DEDUCT)
                .lt(InventoryLogEntity::getCreateTime, LocalDateTime.now().minusMinutes(minAgeMinutes))
                .gt(InventoryLogEntity::getId, cursor)
                .notExists("select 1 from t_inventory_log r where r.order_no = t_inventory_log.order_no"
                        + " and r.product_id = t_inventory_log.product_id and r.type = '"
                        + TYPE_RECONCILE + "'")
                .orderByAsc(InventoryLogEntity::getId)
                .last("limit " + limit));
    }

    /**
     * 扣减单行。用数据库条件更新一步到位，不再"读-判断-改"：
     * 后者在并发下必然大量版本冲突，重试次数再多也只是把冲突往后推。
     */
    private void deductOne(InventoryItemRequest item) {
        if (inventoryMapper.deductAvailable(item.productId(), item.quantity()) > 0) {
            evictCacheAfterCommit(item.productId());
            return;
        }
        // 更新 0 行有两种可能：库存不够，或者这条库存记录根本不存在。再查一次才能给出准确原因
        InventoryEntity latest = findInventory(item.productId());
        throw new BizException(
                ErrorCode.INVENTORY_NOT_ENOUGH, "商品 " + item.productId() + " 库存不足，剩余 " + latest.getAvailable());
    }

    private void increaseOne(InventoryItemRequest item) {
        if (inventoryMapper.increaseAvailable(item.productId(), item.quantity()) > 0) {
            evictCacheAfterCommit(item.productId());
            return;
        }
        // 回补失败只可能是记录被删了，抛出去让订单侧记录，留给补偿任务
        throw new BizException(ErrorCode.INVENTORY_NOT_FOUND, "商品 " + item.productId() + " 未配置库存，回补失败");
    }

    /**
     * 缓存失效必须等事务提交后再做。在事务内就删，会出现这个窗口：
     * 删缓存 → 另一个读请求 miss 去查库（本事务未提交，读到旧值）→ 把旧值写回缓存 5 分钟 → 本事务提交。
     * 结果缓存里挂着旧库存，比不缓存更糟。提交后删只剩"多一次 miss"，方向是安全的。
     */
    private void evictCacheAfterCommit(Long productId) {
        String key = CacheKeys.inventory(productId);
        if (!TransactionSynchronizationManager.isSynchronizationActive()) {
            cacheHelper.delete(key);
            return;
        }
        TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
            @Override
            public void afterCommit() {
                cacheHelper.delete(key);
            }
        });
    }

    private InventoryEntity findInventory(Long productId) {
        InventoryEntity inventory = inventoryMapper.selectOne(
                new LambdaQueryWrapper<InventoryEntity>().eq(InventoryEntity::getProductId, productId));
        if (inventory == null) {
            throw new BizException(ErrorCode.INVENTORY_NOT_FOUND, "商品 " + productId + " 未配置库存");
        }
        return inventory;
    }

    /**
     * 写流水并借唯一索引做幂等闸门：插入成功说明本次是首次处理，返回 true；
     * 命中 (order_no, product_id, type) 唯一键说明已经处理过，返回 false 由调用方跳过。
     * 必须在改动库存之前调用，插入失败时整个事务回滚，流水与库存不会错位。
     */
    private boolean tryRecordFlow(String orderNo, InventoryItemRequest item, String type) {
        InventoryLogEntity logEntity = new InventoryLogEntity();
        logEntity.setOrderNo(orderNo);
        logEntity.setProductId(item.productId());
        logEntity.setQuantity(item.quantity());
        logEntity.setType(type);
        try {
            inventoryLogMapper.insert(logEntity);
            return true;
        } catch (DuplicateKeyException ex) {
            return false;
        }
    }

    /** 取这单这件商品的扣减流水（唯一键保证最多一条）；拿实体是为了用真实扣减数量回补 */
    private InventoryLogEntity findDeductFlow(String orderNo, Long productId) {
        return inventoryLogMapper.selectOne(new LambdaQueryWrapper<InventoryLogEntity>()
                .eq(InventoryLogEntity::getOrderNo, orderNo)
                .eq(InventoryLogEntity::getProductId, productId)
                .eq(InventoryLogEntity::getType, TYPE_DEDUCT)
                .last("limit 1"));
    }
}
