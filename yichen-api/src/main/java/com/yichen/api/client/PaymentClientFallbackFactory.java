package com.yichen.api.client;

import com.yichen.api.dto.PaymentCloseResult;
import com.yichen.api.dto.PaymentCreateRequest;
import com.yichen.api.dto.PaymentCreateResponse;
import com.yichen.api.dto.PaymentInfoDTO;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.BizExceptions;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.cloud.openfeign.FallbackFactory;
import org.springframework.stereotype.Component;

@Component
public class PaymentClientFallbackFactory implements FallbackFactory<PaymentClient> {

    private static final Logger log = LoggerFactory.getLogger(PaymentClientFallbackFactory.class);

    @Override
    public PaymentClient create(Throwable cause) {
        BizException bizException = BizExceptions.isBusiness(cause) ? BizExceptions.find(cause) : null;
        return new PaymentClient() {
            @Override
            public Result<PaymentCreateResponse> create(PaymentCreateRequest request) {
                if (bizException != null) {
                    throw bizException;
                }
                log.error("支付单创建失败 orderNo={}", request.orderNo(), cause);
                throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "支付服务暂不可用，请稍后重试");
            }

            @Override
            public Result<PaymentInfoDTO> getByOrderNo(String orderNo) {
                if (bizException != null) {
                    throw bizException;
                }
                // 对账是后台任务，查不到就当"这轮跳过"，不要因为下游抖动把对账线程打崩
                log.warn("对账查询支付单失败 orderNo={}", orderNo, cause);
                return Result.ok(null);
            }

            @Override
            public Result<PaymentCloseResult> closeByOrderNo(String orderNo) {
                if (bizException != null) {
                    throw bizException;
                }
                // 关单是后台任务：关不掉这一轮就先不关，宁可晚关也不能把已付款的单关掉
                log.warn("关闭支付单失败，本轮跳过该订单 orderNo={}", orderNo, cause);
                return Result.ok(null);
            }
        };
    }
}
