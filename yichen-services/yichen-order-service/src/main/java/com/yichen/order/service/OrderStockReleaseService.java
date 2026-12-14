package com.yichen.order.service;

import com.yichen.api.client.InventoryClient;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryItemRequest;
import com.yichen.api.dto.InventoryRollbackResponse;
import com.yichen.common.core.api.Result;
import com.yichen.order.entity.OrderItemEntity;
import java.util.List;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

/**
 * 关单后的库存回补。超时关单和用户主动取消共用一份实现：
 * 回补走库存服务的 {@code /internal/inventory/rollback}，靠 (订单号, 商品, 类型) 唯一索引幂等，
 * 重复调用不会多加库存。失败只累加 {@code release_attempts}，由补偿任务重试，超阈值留给人工。
 */
@Service
public class OrderStockReleaseService {

    private static final Logger log = LoggerFactory.getLogger(OrderStockReleaseService.class);

    private final OrderPersistService persistService;
    private final InventoryClient inventoryClient;

    public OrderStockReleaseService(OrderPersistService persistService, InventoryClient inventoryClient) {
        this.persistService = persistService;
        this.inventoryClient = inventoryClient;
    }

    public boolean release(String orderNo) {
        List<OrderItemEntity> items = persistService.itemsOf(orderNo);
        if (items.isEmpty()) {
            // 明细缺失确实无从下手，但"无从下手"不等于"处理完成"：原来直接标记已回补，这笔单
            // 从此既不在待回补清单里，也没人知道库存少还了。改成记失败次数，让它按正常重试节奏
            // 累积到阈值、进毒单清单，至少"有单没能自动回补"这件事是可见的。
            persistService.increaseReleaseAttempts(orderNo);
            log.error("订单明细缺失，无法回补，已累计重试次数 orderNo={}", orderNo);
            return false;
        }
        List<InventoryItemRequest> requests = items.stream()
                .map(item -> new InventoryItemRequest(item.getProductId(), item.getQuantity()))
                .toList();
        try {
            Result<InventoryRollbackResponse> response =
                    inventoryClient.rollback(new InventoryDeductRequest(orderNo, requests));
            InventoryRollbackResponse result = response == null ? null : response.data();
            if (result != null && (result.skipped() > 0 || result.adjusted() > 0)) {
                // 跳过/纠正都不算失败，但必须留痕：跳过说明这单没扣过这件，纠正说明明细与流水对不上，
                // 两者都是数据异常的信号，不能混在"回补成功"里悄悄过去
                log.warn(
                        "库存回补有差异 orderNo={} released={} skipped={} adjusted={} 跳过={} 纠正={}",
                        orderNo,
                        result.released(),
                        result.skipped(),
                        result.adjusted(),
                        result.skippedProducts(),
                        result.adjustedProducts());
            }
            persistService.markStockReleased(orderNo);
            log.info("库存已回补 orderNo={} items={}", orderNo, requests.size());
            return true;
        } catch (RuntimeException ex) {
            persistService.increaseReleaseAttempts(orderNo);
            log.error("库存回补失败，等待重试 orderNo={} items={}", orderNo, requests.size(), ex);
            return false;
        }
    }
}
