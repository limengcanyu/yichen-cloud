package com.yichen.api.client;

import com.yichen.api.dto.ProductDTO;
import com.yichen.common.core.api.Result;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.common.core.exception.BizExceptions;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.cloud.openfeign.FallbackFactory;
import org.springframework.stereotype.Component;

/**
 * 商品服务降级：查不到商品时不允许继续下单，直接失败并给出可读提示。
 */
@Component
public class ProductClientFallbackFactory implements FallbackFactory<ProductClient> {

    private static final Logger log = LoggerFactory.getLogger(ProductClientFallbackFactory.class);

    @Override
    public ProductClient create(Throwable cause) {
        BizException bizException = BizExceptions.isBusiness(cause) ? BizExceptions.find(cause) : null;
        return id -> {
            // 商品不存在（2001）/已下架（2002）这类业务结论要保留，不能降级成 503
            if (bizException != null) {
                throw bizException;
            }
            log.warn("商品服务调用失败 id={}", id, cause);
            throw new BizException(ErrorCode.SERVICE_UNAVAILABLE, "商品服务暂不可用，请稍后重试");
        };
    }
}