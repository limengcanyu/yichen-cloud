package com.yichen.inventory.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryItemRequest;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.exception.BizException;
import com.yichen.inventory.entity.InventoryEntity;
import com.yichen.inventory.entity.InventoryLogEntity;
import com.yichen.inventory.mapper.InventoryLogMapper;
import com.yichen.inventory.mapper.InventoryMapper;
import java.util.ArrayList;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InjectMocks;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

@ExtendWith(MockitoExtension.class)
class InventoryServiceTest {

    @Mock
    private InventoryMapper inventoryMapper;

    @Mock
    private InventoryLogMapper inventoryLogMapper;

    @Mock
    private RedisCacheHelper cacheHelper;

    @InjectMocks
    private InventoryService inventoryService;

    /** 记录流水插入顺序，用于断言加锁顺序 */
    private final List<Long> flowOrder = new ArrayList<>();

    @Test
    void should_throw_when_stock_not_enough() {
        // 条件更新影响 0 行 = 库存不够；再查一次只是为了让提示里的"剩余 N 件"准确
        when(inventoryMapper.deductAvailable(1001L, 5)).thenReturn(0);
        when(inventoryMapper.selectOne(any())).thenReturn(inventoryOf(1001L, 1));

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261208001", List.of(new InventoryItemRequest(1001L, 5)));

        assertThatThrownBy(() -> inventoryService.deduct(request))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(3001));
    }

    @Test
    void should_throw_when_inventory_missing() {
        when(inventoryMapper.deductAvailable(9999L, 1)).thenReturn(0);
        when(inventoryMapper.selectOne(any())).thenReturn(null);

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261208002", List.of(new InventoryItemRequest(9999L, 1)));

        assertThatThrownBy(() -> inventoryService.deduct(request))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(3002));
    }

    @Test
    void should_skip_deduct_when_flow_already_recorded() {
        // 唯一索引拦住了重复流水，说明这是 Feign 超时后的重试，不能再扣一次
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class)))
                .thenThrow(new DuplicateKeyException("uk_order_product_type"));

        inventoryService.deduct(
                new InventoryDeductRequest("OD20261209001", List.of(new InventoryItemRequest(1001L, 1))));

        verify(inventoryMapper, never()).deductAvailable(any(), any(Integer.class));
    }

    @Test
    void should_rollback_only_once_when_called_repeatedly() {
        when(inventoryLogMapper.selectOne(any())).thenReturn(deductFlow(1001L, 2));
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.increaseAvailable(1001L, 2)).thenReturn(1);

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261209002", List.of(new InventoryItemRequest(1001L, 2)));

        InventoryRollbackResponse first = inventoryService.rollback(request);
        // 第二次调用命中唯一索引：跳过，不再加库存
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class)))
                .thenThrow(new DuplicateKeyException("uk_order_product_type"));
        InventoryRollbackResponse second = inventoryService.rollback(request);

        assertThat(first.released()).isEqualTo(1);
        assertThat(second.released()).isZero();
        verify(inventoryMapper, times(1)).increaseAvailable(1001L, 2);
    }

    @Test
    void should_skip_rollback_when_no_deduct_flow() {
        when(inventoryLogMapper.selectOne(any())).thenReturn(null);

        InventoryRollbackResponse result = inventoryService.rollback(
                new InventoryDeductRequest("OD20261209003", List.of(new InventoryItemRequest(1001L, 1))));

        // 没扣过就没什么可还的，但必须把"跳过了"报给订单侧，否则外部只看到 200
        assertThat(result.skipped()).isEqualTo(1);
        assertThat(result.skippedProducts()).containsExactly(1001L);
        assertThat(result.released()).isZero();
        verify(inventoryLogMapper, never()).insert(any(InventoryLogEntity.class));
        verify(inventoryMapper, never()).increaseAvailable(any(), any(Integer.class));
    }

    @Test
    void should_rollback_by_deduct_flow_quantity_not_request_quantity() {
        // 明细写着 5 件，但当时实际只扣了 2 件：按请求回补会凭空多还 3 件
        when(inventoryLogMapper.selectOne(any())).thenReturn(deductFlow(1001L, 2));
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.increaseAvailable(1001L, 2)).thenReturn(1);

        InventoryRollbackResponse result = inventoryService.rollback(
                new InventoryDeductRequest("OD20261209005", List.of(new InventoryItemRequest(1001L, 5))));

        verify(inventoryMapper).increaseAvailable(1001L, 2);
        assertThat(result.adjusted()).isEqualTo(1);
        assertThat(result.adjustedProducts()).containsExactly(1001L);
        assertThat(result.released()).isEqualTo(1);
    }

    private InventoryLogEntity deductFlow(Long productId, int quantity) {
        InventoryLogEntity flow = new InventoryLogEntity();
        flow.setOrderNo("OD20261209002");
        flow.setProductId(productId);
        flow.setQuantity(quantity);
        flow.setType("DEDUCT");
        return flow;
    }

    @Test
    void should_merge_duplicate_items_before_deducting() {
        // 同一商品两行（1 + 2）必须按总数 3 扣，流水也只能有一条——否则只扣第一行，等于少扣
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.deductAvailable(1001L, 3)).thenReturn(1);

        inventoryService.deduct(new InventoryDeductRequest(
                "OD20261209004", List.of(new InventoryItemRequest(1001L, 1), new InventoryItemRequest(1001L, 2))));

        // 关键断言：扣的是合并后的 3，且只扣一次——否则两行只扣第一行等于少扣
        verify(inventoryMapper, times(1)).deductAvailable(1001L, 3);
        verify(inventoryLogMapper, times(1)).insert(any(InventoryLogEntity.class));
    }

    @Test
    void should_process_products_in_ascending_id_order() {
        // 固定加锁顺序，避免两个订单交叉购买时在行锁上死等
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenAnswer(invocation -> {
            flowOrder.add(((InventoryLogEntity) invocation.getArgument(0)).getProductId());
            return 1;
        });
        when(inventoryMapper.deductAvailable(any(), any(Integer.class))).thenReturn(1);

        inventoryService.deduct(new InventoryDeductRequest(
                "OD20261209005",
                List.of(
                        new InventoryItemRequest(1003L, 1),
                        new InventoryItemRequest(1001L, 1),
                        new InventoryItemRequest(1002L, 1))));

        assertThat(flowOrder).containsExactly(1001L, 1002L, 1003L);
    }

    @Test
    void should_return_flows_of_order() {
        InventoryLogEntity flow = new InventoryLogEntity();
        flow.setOrderNo("OD20261209006");
        flow.setProductId(1001L);
        flow.setQuantity(2);
        flow.setType("DEDUCT");
        when(inventoryLogMapper.selectList(any())).thenReturn(List.of(flow));

        var flows = inventoryService.findFlows("OD20261209006");

        assertThat(flows).hasSize(1);
        assertThat(flows.get(0).type()).isEqualTo("DEDUCT");
        assertThat(flows.get(0).quantity()).isEqualTo(2);
    }

    @Test
    void should_evict_cache_immediately_without_transaction() {
        // 单测里没有事务上下文：直接删缓存，不能把失效动作丢掉
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.deductAvailable(1001L, 1)).thenReturn(1);

        inventoryService.deduct(
                new InventoryDeductRequest("OD20261209007", List.of(new InventoryItemRequest(1001L, 1))));

        verify(cacheHelper).delete("yichen:inventory:1001");
    }

    @Test
    void should_evict_cache_after_transaction_commit() {
        // 事务内不删：提交后再删，避免"删了缓存、别的事务读到旧值又写回去"
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.deductAvailable(1001L, 1)).thenReturn(1);

        TransactionSynchronizationManager.initSynchronization();
        try {
            inventoryService.deduct(
                    new InventoryDeductRequest("OD20261209008", List.of(new InventoryItemRequest(1001L, 1))));

            verify(cacheHelper, never()).delete(anyString());
            TransactionSynchronizationManager.getSynchronizations().forEach(TransactionSynchronization::afterCommit);
            verify(cacheHelper).delete("yichen:inventory:1001");
        } finally {
            TransactionSynchronizationManager.clearSynchronization();
        }
    }

    @Test
    void should_report_not_enough_not_conflict_when_losing_race() {
        // 条件更新影响 0 行就是"被别人抢先扣完了"，这是正常的库存不足，
        // 不是异常冲突——旧实现这里会抛 CONFLICT(409)，再被 fallback 降级成 503
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.deductAvailable(1001L, 1)).thenReturn(0);
        when(inventoryMapper.selectOne(any())).thenReturn(inventoryOf(1001L, 0));

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261210001", List.of(new InventoryItemRequest(1001L, 1)));

        assertThatThrownBy(() -> inventoryService.deduct(request))
                .isInstanceOf(BizException.class)
                .hasMessageContaining("剩余 0")
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(3001));
    }

    @Test
    void should_not_retry_after_conditional_update_fails() {
        // 旧实现重试 3 次，每次都是一次 SELECT + 一次 UPDATE；并发下这三次重试几乎必然全部失败，
        // 白白放大数据库压力。现在失败即终局，只允许一次额外的 SELECT 用于组织错误信息
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.deductAvailable(1001L, 1)).thenReturn(0);
        when(inventoryMapper.selectOne(any())).thenReturn(inventoryOf(1001L, 0));

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261210002", List.of(new InventoryItemRequest(1001L, 1)));

        assertThatThrownBy(() -> inventoryService.deduct(request)).isInstanceOf(BizException.class);
        verify(inventoryMapper, times(1)).deductAvailable(1001L, 1);
    }

    private InventoryEntity inventoryOf(Long productId, int available) {
        InventoryEntity inventory = new InventoryEntity();
        inventory.setProductId(productId);
        inventory.setAvailable(available);
        inventory.setLocked(0);
        return inventory;
    }
}
