package com.yichen.common.mq.codec;

import com.yichen.common.mq.event.EventEnvelope;
import tools.jackson.databind.ObjectMapper;

/**
 * 事件编解码。消费端拿到的是字符串，先解信封再转具体负载，
 * 这样新增事件类型不需要改动监听器签名。
 */
public class EventEnvelopeCodec {

    private final ObjectMapper objectMapper;

    public EventEnvelopeCodec(ObjectMapper objectMapper) {
        this.objectMapper = objectMapper;
    }

    public String encode(EventEnvelope envelope) {
        return objectMapper.writeValueAsString(envelope);
    }

    public EventEnvelope decode(String json) {
        return objectMapper.readValue(json, EventEnvelope.class);
    }

    public <T> T payload(EventEnvelope envelope, Class<T> type) {
        return objectMapper.convertValue(envelope.payload(), type);
    }
}
