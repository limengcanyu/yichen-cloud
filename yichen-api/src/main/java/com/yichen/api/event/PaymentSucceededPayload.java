package com.yichen.api.event;

import java.math.BigDecimal;
import java.time.Instant;

public record PaymentSucceededPayload(String paymentNo, String orderNo, BigDecimal amount, Instant paidAt) {}
