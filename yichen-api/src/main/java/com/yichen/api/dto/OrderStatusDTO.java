package com.yichen.api.dto;

/**
 * 订单状态快照，只给服务间内部调用用。
 *
 * <p>支付服务清理僵尸单时需要知道"这个订单还在等付款吗"：订单已取消或已不存在，
 * 支付单就不该继续挂着 WAIT_PAY；订单还在等付款（PENDING_PAYMENT），一个字都不能动。
 * 只要状态一个字段，不传商品、金额、用户，避免调用方顺手依赖订单的其它字段。
 */
public record OrderStatusDTO(String orderNo, String status) {

    /** 订单不存在。单独一个常量，避免调用方拿 "NULL"/"UNKNOWN" 之类的字符串去猜 */
    public static final String STATUS_MISSING = "MISSING";

    public boolean missing() {
        return STATUS_MISSING.equals(status);
    }
}
