package com.yichen.common.mq.event;

/**
 * 主题常量。命名约定 yichen-{domain}-{action}，禁止在业务代码里手写字符串。
 */
public final class KafkaTopics {

    public static final String ORDER_CREATED = "yichen-order-created";
    public static final String PAYMENT_SUCCEEDED = "yichen-payment-succeeded";

    private KafkaTopics() {
    }
}