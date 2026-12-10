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
        when(inventoryMapper.selectOne(any())).thenReturn(inventoryOf(1001L, 1));

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261208001", List.of(new InventoryItemRequest(1001L, 5)));

        assertThatThrownBy(() -> inventoryService.deduct(request))
                .isInstanceOf(BizException.class)
                .satisfies(ex -> assertThat(((BizException) ex).getCode()).isEqualTo(3001));
    }

    @Test
    void should_throw_when_inventory_missing() {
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

        verify(inventoryMapper, never()).updateById(any(InventoryEntity.class));
    }

    @Test
    void should_rollback_only_once_when_called_repeatedly() {
        InventoryEntity inventory = inventoryOf(1001L, 10);
        when(inventoryLogMapper.selectCount(any())).thenReturn(1L);
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.selectOne(any())).thenReturn(inventory);
        when(inventoryMapper.updateById(any(InventoryEntity.class))).thenReturn(1);

        InventoryDeductRequest request =
                new InventoryDeductRequest("OD20261209002", List.of(new InventoryItemRequest(1001L, 2)));

        inventoryService.rollback(request);
        // 第二次调用命中唯一索引：跳过，不再加库存
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class)))
                .thenThrow(new DuplicateKeyException("uk_order_product_type"));
        inventoryService.rollback(request);

        assertThat(inventory.getAvailable()).isEqualTo(12);
        verify(inventoryMapper, times(1)).updateById(any(InventoryEntity.class));
    }

    @Test
    void should_skip_rollback_when_no_deduct_flow() {
        when(inventoryLogMapper.selectCount(any())).thenReturn(0L);

        inventoryService.rollback(
                new InventoryDeductRequest("OD20261209003", List.of(new InventoryItemRequest(1001L, 1))));

        verify(inventoryLogMapper, never()).insert(any(InventoryLogEntity.class));
        verify(inventoryMapper, never()).updateById(any(InventoryEntity.class));
    }

    @Test
    void should_merge_duplicate_items_before_deducting() {
        // 同一商品两行（1 + 2）必须按总数 3 扣，流水也只能有一条——否则只扣第一行，等于少扣
        InventoryEntity inventory = inventoryOf(1001L, 10);
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.selectOne(any())).thenReturn(inventory);
        when(inventoryMapper.updateById(any(InventoryEntity.class))).thenReturn(1);

        inventoryService.deduct(new InventoryDeductRequest(
                "OD20261209004", List.of(new InventoryItemRequest(1001L, 1), new InventoryItemRequest(1001L, 2))));

        assertThat(inventory.getAvailable()).isEqualTo(7);
        verify(inventoryLogMapper, times(1)).insert(any(InventoryLogEntity.class));
        verify(inventoryMapper, times(1)).updateById(any(InventoryEntity.class));
    }

    @Test
    void should_process_products_in_ascending_id_order() {
        // 固定加锁顺序，避免两个订单交叉购买时在行锁上死等
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenAnswer(invocation -> {
            flowOrder.add(((InventoryLogEntity) invocation.getArgument(0)).getProductId());
            return 1;
        });
        when(inventoryMapper.selectOne(any())).thenAnswer(invocation -> {
            InventoryEntity entity = new InventoryEntity();
            entity.setAvailable(100);
            entity.setLocked(0);
            entity.setVersion(0);
            return entity;
        });
        when(inventoryMapper.updateById(any(InventoryEntity.class))).thenReturn(1);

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
        InventoryEntity inventory = inventoryOf(1001L, 10);
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.selectOne(any())).thenReturn(inventory);
        when(inventoryMapper.updateById(any(InventoryEntity.class))).thenReturn(1);

        inventoryService.deduct(
                new InventoryDeductRequest("OD20261209007", List.of(new InventoryItemRequest(1001L, 1))));

        verify(cacheHelper).delete("yichen:inventory:1001");
    }

    @Test
    void should_evict_cache_after_transaction_commit() {
        // 事务内不删：提交后再删，避免"删了缓存、别的事务读到旧值又写回去"
        InventoryEntity inventory = inventoryOf(1001L, 10);
        when(inventoryLogMapper.insert(any(InventoryLogEntity.class))).thenReturn(1);
        when(inventoryMapper.selectOne(any())).thenReturn(inventory);
        when(inventoryMapper.updateById(any(InventoryEntity.class))).thenReturn(1);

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

    private InventoryEntity inventoryOf(Long productId, int available) {
        InventoryEntity inventory = new InventoryEntity();
        inventory.setProductId(productId);
        inventory.setAvailable(available);
        inventory.setLocked(0);
        return inventory;
    }
}
