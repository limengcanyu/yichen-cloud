package com.yichen.order.entity;

import com.baomidou.mybatisplus.annotation.TableName;
import com.yichen.common.data.entity.BaseEntity;
import java.time.LocalDateTime;
import lombok.Getter;
import lombok.Setter;

/**
 * 订单事件本地消息表。落单与"要发的事件"写在同一个数据库事务里，
 * 事务提交即代表"这事发生了、事件一定要发出去"，不再依赖进程内存里的队列。
 */
@Getter
@Setter
@TableName("t_order_event_outbox")
public class OrderEventOutboxEntity extends BaseEntity {

    /** 事件唯一 ID，消费端幂等键；重试时保持不变 */
    private String eventId;

    private String topic;

    /** 分区键，用 order_no，保证同单事件有序 */
    private String bizKey;

    /** 已编码的事件信封 JSON，中继原样发出 */
    private String payload;

    /** PENDING 待投递 / SENT 已投递 / DEAD 重试用尽 */
    private String status;

    private Integer attempts;

    private LocalDateTime nextRetryTime;

    private String lastError;
}
