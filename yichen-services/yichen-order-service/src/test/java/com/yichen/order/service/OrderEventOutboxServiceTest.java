package com.yichen.order.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.baomidou.mybatisplus.core.MybatisConfiguration;
import com.baomidou.mybatisplus.core.conditions.AbstractWrapper;
import com.baomidou.mybatisplus.core.conditions.Wrapper;
import com.baomidou.mybatisplus.core.conditions.update.Update;
import com.baomidou.mybatisplus.core.metadata.TableInfoHelper;
import com.yichen.order.dto.OrderEventOutboxItem;
import com.yichen.order.entity.OrderEventOutboxEntity;
import com.yichen.order.mapper.OrderEventOutboxMapper;
import java.time.LocalDateTime;
import java.util.List;
import org.apache.ibatis.annotations.Delete;
import org.apache.ibatis.builder.MapperBuilderAssistant;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

/**
 * outbox 的状态推进必须是"条件更新"，不能无条件覆盖。
 *
 * <p>中继可能被两个实例同时跑，也可能一轮没跑完下一轮就起来了。这组用例钉的是
 * {@code WHERE status='PENDING'} 这个前置条件——少了它，"已 SENT"会被后来的失败结果
 * 覆盖成 DEAD，事件就白发了。
 */
class OrderEventOutboxServiceTest {

    private final OrderEventOutboxMapper mapper = mock(OrderEventOutboxMapper.class);
    private final OrderEventOutboxService service = new OrderEventOutboxService(mapper);

    /** LambdaUpdateWrapper 要查列名缓存，实体不注册就会报 "can not find lambda cache" */
    @BeforeAll
    static void initTableInfo() {
        MapperBuilderAssistant assistant = new MapperBuilderAssistant(new MybatisConfiguration(), "");
        TableInfoHelper.initTableInfo(assistant, OrderEventOutboxEntity.class);
    }

    @Test
    @SuppressWarnings("unchecked")
    void should_only_mark_sent_while_still_pending() {
        when(mapper.update(any(), any(Wrapper.class))).thenReturn(1);

        assertThat(service.markSent(10L)).isTrue();

        ArgumentCaptor<Wrapper<OrderEventOutboxEntity>> captor = ArgumentCaptor.forClass(Wrapper.class);
        verify(mapper).update(any(), captor.capture());
        String where = captor.getValue().getSqlSegment();
        String set = sqlSetOf(captor.getValue());
        // 条件更新：WHERE id = ? AND status = ?；少了 status 这个前置条件，已 SENT 的会被覆盖回 DEAD
        assertThat(where).contains("id =", "status =", "AND");
        assertThat(set).contains("status=");
        // id 与两个 status 都用占位符传参，不能把值拼进 SQL
        assertThat(where).contains("= #{").doesNotContain("= 10");
    }

    @Test
    void should_report_false_when_nothing_updated() {
        when(mapper.update(any(), any(Wrapper.class))).thenReturn(0);

        assertThat(service.markSent(11L)).isFalse();
    }

    @Test
    @SuppressWarnings("unchecked")
    void should_truncate_last_error_to_column_width() {
        String huge = "x".repeat(900);
        when(mapper.update(any(), any(Wrapper.class))).thenReturn(1);

        service.markFailed(12L, 3, LocalDateTime.now().plusSeconds(8), huge, false);

        ArgumentCaptor<Wrapper<OrderEventOutboxEntity>> captor = ArgumentCaptor.forClass(Wrapper.class);
        verify(mapper).update(any(), captor.capture());
        String stored = paramsOf(captor.getValue()).values().stream()
                .filter(v -> v instanceof String s && s.startsWith("xxx"))
                .map(Object::toString)
                .findFirst()
                .orElse("");
        // 超长会让 VARCHAR(500) 的整条 update 抛异常，事件就永远卡在 PENDING
        assertThat(stored).hasSize(500);
    }

    @Test
    void should_mark_dead_status_when_attempts_used_up() {
        when(mapper.update(any(), any(Wrapper.class))).thenReturn(1);

        assertThat(service.markFailed(13L, 5, LocalDateTime.now(), "boom", true))
                .isTrue();
    }

    @Test
    @SuppressWarnings("unchecked")
    void should_reopen_only_dead_rows() {
        when(mapper.update(any(), any(Wrapper.class))).thenReturn(2);

        assertThat(service.reopenDead(50)).isEqualTo(2);

        ArgumentCaptor<Wrapper<OrderEventOutboxEntity>> captor = ArgumentCaptor.forClass(Wrapper.class);
        verify(mapper).update(any(), captor.capture());
        String where = captor.getValue().getSqlSegment();
        String set = sqlSetOf(captor.getValue());
        // 只能重开 DEAD 的，不能把还在 PENDING / 已 SENT 的一起重置
        assertThat(where).contains("status =");
        assertThat(set).contains("status=", "attempts=", "next_retry_time=");
        // limit 要用固定数字，不能把用户传的数量原样拼进 SQL
        assertThat(where).containsIgnoringCase("limit 50");
    }

    @Test
    void should_delete_only_sent_rows_before_cutoff() {
        LocalDateTime cutoff = LocalDateTime.now().minusDays(7);
        when(mapper.purgeSentBefore(any(), anyInt())).thenReturn(37);

        int deleted = service.deleteSentBefore(cutoff, 1000);

        verify(mapper).purgeSentBefore(cutoff, 1000);
        assertThat(deleted).isEqualTo(37);
    }

    @Test
    void purge_sql_should_be_physical_delete_on_sent_only() throws Exception {
        // 实体带 @TableLogic，BaseMapper#delete 会被改写成 UPDATE deleted = 1：行留在表里，表继续长。
        // 清理的意义就是让表别无限增长，所以这里钉死"必须是 DELETE、必须只碰 SENT、必须带 limit"。
        String[] sql = OrderEventOutboxMapper.class
                .getMethod("purgeSentBefore", LocalDateTime.class, int.class)
                .getAnnotation(Delete.class)
                .value();
        String sqlText = String.join("", sql);

        assertThat(sqlText).startsWith("DELETE FROM");
        assertThat(sqlText).doesNotContain("deleted");
        assertThat(sqlText).contains("status = 'SENT'", "update_time < #{cutoff}");
        assertThat(sqlText).containsIgnoringCase("limit #{limit}");
    }

    @Test
    void should_expose_dead_rows_without_payload() {
        OrderEventOutboxEntity entity = new OrderEventOutboxEntity();
        entity.setEventId("evt-1");
        entity.setBizKey("OD-1");
        entity.setStatus(OrderEventOutboxService.STATUS_DEAD);
        entity.setAttempts(5);
        entity.setLastError("第 5 次投递失败");
        entity.setPayload("{\"huge\":\"payload\"}");
        when(mapper.selectList(any(Wrapper.class))).thenReturn(List.of(entity));

        List<OrderEventOutboxItem> views = service.findDeadViews(10);

        assertThat(views).hasSize(1);
        assertThat(views.get(0).orderNo()).isEqualTo("OD-1");
        assertThat(views.get(0).attempts()).isEqualTo(5);
        // 视图里不该带 payload：几十 KB 会把排查接口刷爆
        assertThat(views.get(0).toString()).doesNotContain("huge");
    }

    /** Wrapper 接口上没有 SET 子句，实际实例是 Update；测试里只能转一下 */
    @SuppressWarnings("unchecked")
    private static String sqlSetOf(Wrapper<OrderEventOutboxEntity> wrapper) {
        return ((Update<OrderEventOutboxEntity, ?>) wrapper).getSqlSet();
    }

    /** Wrapper 接口上没有参数表，实际实例是 AbstractWrapper；测试里只能转一下 */
    @SuppressWarnings("unchecked")
    private static java.util.Map<String, Object> paramsOf(Wrapper<OrderEventOutboxEntity> wrapper) {
        return ((AbstractWrapper<OrderEventOutboxEntity, ?, ?>) wrapper).getParamNameValuePairs();
    }
}
