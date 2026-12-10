package com.yichen.common.core.enums;

/**
 * 全局错误码。约定：
 * 2xx  成功
 * 4xx  调用方问题（参数、认证、权限、限流）
 * 5xx  服务端问题（系统异常、下游不可用）
 * 1xxx~5xxx  业务错误码，按服务号段划分，便于日志检索与前端分支处理
 */
public enum ErrorCode {
    SUCCESS(200, "成功"),

    BAD_REQUEST(400, "请求参数不合法"),
    UNAUTHORIZED(401, "未认证或登录已过期"),
    FORBIDDEN(403, "无权访问该资源"),
    NOT_FOUND(404, "资源不存在"),
    // 只用于表达 HTTP 语义。不要拿它当"业务结论"抛给下游服务：
    // 409 < 1000，BizExceptions.isBusiness 会判定为非业务错误，
    // Feign 的 fallback 随即把 409 降级成 503"服务不可用"，前端拿不到真实原因。
    // 需要跨服务传递的业务失败，一律在 1xxx~5xxx 中定义专属码。
    CONFLICT(409, "资源状态冲突"),
    TOO_MANY_REQUESTS(429, "请求过于频繁，请稍后重试"),

    INTERNAL_ERROR(500, "系统繁忙，请稍后重试"),
    REMOTE_CALL_FAILED(502, "下游服务调用失败"),
    SERVICE_UNAVAILABLE(503, "服务暂时不可用"),

    USER_NOT_FOUND(1001, "用户不存在"),
    USER_PASSWORD_ERROR(1002, "用户名或密码错误"),
    USER_DISABLED(1003, "账号已被禁用"),
    USERNAME_EXISTS(1004, "用户名已存在"),

    PRODUCT_NOT_FOUND(2001, "商品不存在"),
    PRODUCT_OFF_SALE(2002, "商品已下架"),

    INVENTORY_NOT_ENOUGH(3001, "库存不足"),
    INVENTORY_NOT_FOUND(3002, "库存记录不存在"),

    ORDER_NOT_FOUND(4001, "订单不存在"),
    ORDER_STATUS_INVALID(4002, "订单状态不允许该操作"),
    ORDER_DUPLICATE_SUBMIT(4003, "订单重复提交"),

    PAYMENT_NOT_FOUND(5001, "支付单不存在"),
    PAYMENT_STATUS_INVALID(5002, "支付单状态不允许该操作"),

    REFUND_NOT_FOUND(5003, "退款单不存在"),
    REFUND_STATUS_INVALID(5004, "退款单状态不允许该操作"),
    REFUND_FAILED(5005, "退款执行失败"),

    PAYMENT_CALLBACK_INVALID(5006, "支付回调验签失败"),
    PAYMENT_AMOUNT_MISMATCH(5007, "支付回调金额与支付单不一致"),
    PAYMENT_CALLBACK_REPLAY(5008, "重复的支付回调通知");

    private final int code;
    private final String message;

    ErrorCode(int code, String message) {
        this.code = code;
        this.message = message;
    }

    public int getCode() {
        return code;
    }

    public String getMessage() {
        return message;
    }

    /**
     * 对应的 HTTP 状态码。4xx/5xx 段直接沿用，业务码（1xxx~5xxx）按语义映射，
     * 避免接口一律返回 200 让网关、监控、客户端都误判成功。
     */
    public int getHttpStatus() {
        if (code >= 400 && code <= 599) {
            return code;
        }
        return switch (code) {
            case 1001, 2001, 3002, 4001, 5001, 5003 -> 404;
            case 1002, 1003, 5006 -> 401;
            case 5005 -> 502;
            default -> 409;
        };
    }
}
