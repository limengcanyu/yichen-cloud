package com.yichen.api.client;

import com.yichen.api.dto.RefundCreateRequest;
import com.yichen.api.dto.RefundInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.BizExceptions;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.cloud.openfeign.FallbackFactory;
import org.springframework.stereotype.Component;

/**
 * 退款降级。建退款单是写操作，降级必须显式失败，不能静默返回成功——
 * 否则"用户付了钱、订单关了、退款单没建"，钱就真的卡住了。
 * 失败时调用方打 ERROR 日志留人工补齐（真实项目应改用本地消息表或事务消息）。
 */
@Component
public class RefundClientFallbackFactory implements FallbackFactory<RefundClient> {

    private static final Logger log = LoggerFactory.getLogger(RefundClientFallbackFactory.class);

    @Override
    public RefundClient create(Throwable cause) {
        BizException bizException = BizExceptions.isBusiness(cause) ? BizExceptions.find(cause) : null;
        return new RefundClient() {
            @Override
            public Result<RefundInfoDTO> create(RefundCreateRequest request) {
                if (bizException != null) {
                    throw bizException;
                }
                log.error("退款建单失败 orderNo={} paymentNo={}", request.orderNo(), request.paymentNo(), cause);
                throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "退款服务暂不可用");
            }

            @Override
            public Result<RefundInfoDTO> getByOrderNo(String orderNo) {
                if (bizException != null) {
                    throw bizException;
                }
                log.warn("查询退款单失败 orderNo={}", orderNo, cause);
                return Result.ok(null);
            }
        };
    }
}
