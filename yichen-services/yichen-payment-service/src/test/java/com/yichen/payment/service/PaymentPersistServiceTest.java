package com.yichen.payment.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.yichen.payment.entity.PaymentEntity;
import com.yichen.payment.mapper.PaymentMapper;
import com.yichen.payment.mapper.PaymentStatusLogMapper;
import java.math.BigDecimal;
import java.time.LocalDateTime;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.springframework.dao.DuplicateKeyException;

/**
 * 支付单幂等：复用未支付单、并发建单靠唯一索引兜底、回调条件更新只生效一次。
 */
class PaymentPersistServiceTest {

    private final PaymentMapper paymentMapper = mock(PaymentMapper.class);
    private final PaymentStatusLogMapper statusLogMapper = mock(PaymentStatusLogMapper.class);
    private final PaymentPersistService persistService = new PaymentPersistService(paymentMapper, statusLogMapper);

    /** LambdaUpdateWrapper 需要实体的表元信息，纯单测里手动注册一次 */
    @BeforeAll
    static void initTableInfo() {
        TableInfoHelper.initTableInfo(new MapperBuilderAssistant(new MybatisConfiguration(), ""), PaymentEntity.class);
    }

    @Test
    void should_reuse_waiting_payment_when_order_already_has_one() {
        PaymentEntity exists = payment("PAY-EXISTS", "OD1", "WAIT_PAY");
        when(paymentMapper.selectOne(any())).thenReturn(exists);

        PaymentEntity result = persistService.createOrReuse(payment("PAY-NEW", "OD1", "WAIT_PAY"));

        assertThat(result.getPaymentNo()).isEqualTo("PAY-EXISTS");
    }

    @Test
    void should_propagate_unique_conflict_for_caller_to_retry() {
        when(paymentMapper.selectOne(any())).thenReturn(null);
        when(paymentMapper.insert(any(PaymentEntity.class))).thenThrow(new DuplicateKeyException("uk_order_status"));

        assertThatThrownBy(() -> persistService.createOrReuse(payment("PAY-NEW", "OD2", "WAIT_PAY")))
                .isInstanceOf(DuplicateKeyException.class);
    }

    @Test
    void should_report_changed_when_waiting_payment_updated() {
        when(paymentMapper.update(any(), any())).thenReturn(1);

        assertThat(persistService.markPaidIfWaiting("PAY1", LocalDateTime.now(), "mock", "TRADE-1"))
                .isTrue();
    }

    @Test
    void should_report_unchanged_when_payment_already_paid() {
        when(paymentMapper.update(any(), any())).thenReturn(0);

        assertThat(persistService.markPaidIfWaiting("PAY1", LocalDateTime.now(), "mock", "TRADE-1"))
                .isFalse();
    }

    private PaymentEntity payment(String paymentNo, String orderNo, String status) {
        PaymentEntity payment = new PaymentEntity();
        payment.setPaymentNo(paymentNo);
        payment.setOrderNo(orderNo);
        payment.setUserId(1L);
        payment.setAmount(BigDecimal.TEN);
        payment.setStatus(status);
        return payment;
    }
}
