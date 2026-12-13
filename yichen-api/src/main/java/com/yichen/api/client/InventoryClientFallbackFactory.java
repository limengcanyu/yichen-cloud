package com.yichen.api.client;

import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.BizExceptions;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.cloud.openfeign.FallbackFactory;
import org.springframework.stereotype.Component;

/**
 * 库存服务降级。扣减失败必须让下单失败（宁可少卖，不可超卖）；
 * 回滚失败只记录日志，由补偿任务兜底。
 */
@Component
public class InventoryClientFallbackFactory implements FallbackFactory<InventoryClient> {

    private static final Logger log = LoggerFactory.getLogger(InventoryClientFallbackFactory.class);

    @Override
    public InventoryClient create(Throwable cause) {
        // 下游返回的业务错误（库存不足 3001 等）不是"服务不可用"，必须原样上抛，
        // 否则前端只能看到 503，拿不到真正的失败原因，也没法做分支处理；
        // 只有基础设施类失败（下游宕机、超时）才走下面的降级提示
        BizException bizException = BizExceptions.isBusiness(cause) ? BizExceptions.find(cause) : null;
        return new InventoryClient() {
            @Override
            public Result<InventoryDeductResponse> deduct(InventoryDeductRequest request) {
                if (bizException != null) {
                    throw bizException;
                }
                log.error("库存扣减调用失败 orderNo={}", request.orderNo(), cause);
                throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "库存服务暂不可用，请稍后重试");
            }

            /**
             * 回滚失败绝不能返回 ok。返回成功会让调用方（定时关单/取消订单）认为库存已经补回去、
             * 直接把 stock_released 置 1，而库存其实一件没加——补偿任务再也不会捞到这笔单。
             * 抛出去，让调用方累加 release_attempts，重试到顶后进毒单清单等人工。
             */
            @Override
            public Result<InventoryRollbackResponse> rollback(InventoryDeductRequest request) {
                if (bizException != null) {
                    throw bizException;
                }
                log.error("库存回滚调用失败，等待补偿任务重试 orderNo={}", request.orderNo(), cause);
                throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "库存服务暂不可用，库存回补待重试");
            }
        };
    }
}
