package com.yichen.common.core.exception;

/**
 * 异常链工具。Feign 的 fallbackFactory 拿到的是外层包装异常，
 * 需要沿 cause 链找到真正的业务异常，否则业务错误会被误降级成"服务不可用"。
 *
 * <p>区分两类错误：
 * <ul>
 *   <li>业务错误（1000 以上的业务码）：库存不足 3001、商品不存在 2001，必须原样上抛；</li>
 *   <li>基础设施错误（400/401/403/404/429/5xx）：下游不可用、超时，交给降级逻辑给友好提示。</li>
 * </ul>
 */
public final class BizExceptions {

    /** 业务错误码起始值，与 ErrorCode 中 1xxx~5xxx 的规划一致 */
    private static final int BUSINESS_CODE_START = 1000;

    private BizExceptions() {
    }

    public static BizException find(Throwable throwable) {
        Throwable current = throwable;
        while (current != null) {
            if (current instanceof BizException bizException) {
                return bizException;
            }
            current = current.getCause() == current ? null : current.getCause();
        }
        return null;
    }

    /** 异常链里是否带有"业务结论"（而不是下游故障），用于决定降级还是上抛 */
    public static boolean isBusiness(Throwable throwable) {
        BizException bizException = find(throwable);
        return bizException != null && bizException.getCode() >= BUSINESS_CODE_START;
    }
}