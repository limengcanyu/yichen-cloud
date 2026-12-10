package com.yichen.common.core.api;

import static org.assertj.core.api.Assertions.assertThat;

import com.yichen.common.core.enums.ErrorCode;
import org.junit.jupiter.api.Test;
import org.slf4j.MDC;

class ResultTest {

    @Test
    void should_return_success_code_when_ok() {
        Result<String> result = Result.ok("payload");

        assertThat(result.code()).isEqualTo(ErrorCode.SUCCESS.getCode());
        assertThat(result.data()).isEqualTo("payload");
        assertThat(result.isSuccess()).isTrue();
    }

    @Test
    void should_keep_business_code_when_fail() {
        Result<Void> result = Result.fail(ErrorCode.INVENTORY_NOT_ENOUGH);

        assertThat(result.code()).isEqualTo(3001);
        assertThat(result.message()).isEqualTo("库存不足");
        assertThat(result.isSuccess()).isFalse();
    }

    @Test
    void should_carry_trace_id_from_mdc() {
        MDC.put("traceId", "trace-abc");
        try {
            assertThat(Result.ok().traceId()).isEqualTo("trace-abc");
        } finally {
            MDC.remove("traceId");
        }
    }
}
