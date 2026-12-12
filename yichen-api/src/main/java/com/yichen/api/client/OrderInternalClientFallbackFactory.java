package com.yichen.api.client;

import com.yichen.api.dto.OrderStatusDTO;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.BizExceptions;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.cloud.openfeign.FallbackFactory;
import org.springframework.stereotype.Component;

/**
 * 订单内部接口降级。
 *
 * <p>这里故意**返回 null 而不是 false**：对账逻辑把 false 解释为"订单不存在，可以回补库存"。
 * 如果订单服务只是暂时挂了，返回 false 会让它把一笔真实订单的库存错误地加回去——超卖。
 * 返回 null 表示"这轮不知道"，对账任务遇到 null 直接跳过，等下一轮再问。
 */
@Component
public class OrderInternalClientFallbackFactory implements FallbackFactory<OrderInternalClient> {

    private static final Logger log = LoggerFactory.getLogger(OrderInternalClientFallbackFactory.class);

    @Override
    public OrderInternalClient create(Throwable cause) {
        BizException bizException = BizExceptions.isBusiness(cause) ? BizExceptions.find(cause) : null;
        return new OrderInternalClient() {
            @Override
            public Result<Boolean> exists(String orderNo) {
                if (bizException != null) {
                    throw bizException;
                }
                log.warn("对账查询订单是否存在失败，本轮跳过 orderNo={}", orderNo, cause);
                return Result.ok(null);
            }

            @Override
            public Result<OrderStatusDTO> statusOf(String orderNo) {
                if (bizException != null) {
                    throw bizException;
                }
                log.warn("查询订单状态失败，本轮跳过 orderNo={}", orderNo, cause);
                return Result.ok(null);
            }
        };
    }
}
