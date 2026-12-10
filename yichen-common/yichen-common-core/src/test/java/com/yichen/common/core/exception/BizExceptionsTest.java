package com.yichen.common.core.exception;

import static org.assertj.core.api.Assertions.assertThat;

import com.yichen.common.core.enums.ErrorCode;
import org.junit.jupiter.api.Test;

/**
 * 降级判据：业务码（1xxx 起）要上抛给调用方，基础设施错误才交给降级提示。
 */
class BizExceptionsTest {

    @Test
    void should_find_biz_exception_in_cause_chain() {
        Throwable wrapped = new RuntimeException("feign", new BizException(ErrorCode.INVENTORY_NOT_ENOUGH));

        assertThat(BizExceptions.find(wrapped).getCode()).isEqualTo(ErrorCode.INVENTORY_NOT_ENOUGH.getCode());
    }

    @Test
    void should_treat_business_code_as_business() {
        assertThat(BizExceptions.isBusiness(new BizException(ErrorCode.INVENTORY_NOT_ENOUGH)))
                .isTrue();
        assertThat(BizExceptions.isBusiness(new BizException(ErrorCode.PRODUCT_NOT_FOUND)))
                .isTrue();
    }

    @Test
    void should_treat_infrastructure_code_as_not_business() {
        assertThat(BizExceptions.isBusiness(new BizException(ErrorCode.REMOTE_CALL_FAILED)))
                .isFalse();
        assertThat(BizExceptions.isBusiness(new BizException(ErrorCode.SERVICE_UNAVAILABLE)))
                .isFalse();
        assertThat(BizExceptions.isBusiness(new IllegalStateException("boom"))).isFalse();
    }
}
