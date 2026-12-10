package com.yichen.common.core.exception;

/**
 * 下游基础设施故障：连接被拒、超时，或对方返回 5xx / 401 / 403 这类没有业务码的错误。
 *
 * <p>和 {@link BizException} 的区别决定了它怎么被消费：
 * <ul>
 *   <li>熔断器统计的是它。库存不足 3001 是正常的业务结论，20 个并发抢 5 件必然有 15 个，
 *       如果也算失败，抢购一开卖熔断器就会被打开，所有人都收到"服务不可用"。</li>
 *   <li>Feign 的 fallback 也按它走降级分支，给出"请稍后重试"。</li>
 * </ul>
 *
 * <p>由 {@code FeignErrorDecoder} 在响应体里拿不到业务码时构造。
 */
public class DownstreamException extends RuntimeException {

    private final int code;

    public DownstreamException(int code, String message) {
        super(message, null, false, false);
        this.code = code;
    }

    public int getCode() {
        return code;
    }
}
