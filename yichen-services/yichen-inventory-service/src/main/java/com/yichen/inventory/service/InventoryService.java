package com.yichen.inventory.service;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.yichen.api.dto.InventoryDeductRequest;
import com.yichen.api.dto.InventoryDeductResponse;
import com.yichen.api.dto.InventoryItemRequest;
import com.yichen.common.cache.CacheKeys;
import com.yichen.common.cache.RedisCacheHelper;
import com.yichen.common.core.enums.ErrorCode;
import com.yichen.common.core.exception.BizException;
import com.yichen.inventory.dto.InventoryFlowResponse;
import com.yichen.inventory.dto.InventoryResponse;
import com.yichen.inventory.entity.InventoryEntity;
import com.yichen.inventory.entity.InventoryLogEntity;
import com.yichen.inventory.mapper.InventoryLogMapper;
import com.yichen.inventory.mapper.InventoryMapper;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/**
 * 库存核心逻辑。
 * 并发安全依赖 MyBatis-Plus 乐观锁（version 字段）：更新失败重试，超过重试次数直接失败，
 * 宁可让用户重试，也不允许超卖。
 */
@Service
public class InventoryService {

    private static final Logger log = LoggerFactory.getLogger(InventoryService.class);
    private static final int MAX_RETRY = 3;
    private static final String TYPE_DEDUCT = "DEDUCT";
    private static final String TYPE_ROLLBACK = "ROLLBACK";

    private final InventoryMapper inventoryMapper;
    private final InventoryLogMapper inventoryLogMapper;
    private final RedisCacheHelper cacheHelper;

    public InventoryService(
            InventoryMapper inventoryMapper, InventoryLogMapper inventoryLogMapper, RedisCacheHelper cacheHelper) {
        this.inventoryMapper = inventoryMapper;
        this.inventoryLogMapper = inventoryLogMapper;
        this.cacheHelper = cacheHelper;
    }

    /**
     * 整单扣减：任一商品不足则整单回滚（同一事务内），保证下游不会拿到"部分成功"的结果。
     * 同一订单同一商品只允许一条 DEDUCT 流水，Feign 超时重试时直接跳过，避免重复扣减。
     *
     * <p>入参先归一化：按 productId 聚合重复行（流水以 productId 做幂等键，不聚合就会"扣一行、算多行"），
     * 再按 productId 升序处理。排序是为了固定的加锁顺序——两个订单交叉购买商品 A、B 时，
     * 不加排序会在行锁上互相等待，MySQL 直接抛死锁（应用侧只是 500，看不出原因）。
     */
    @Transactional(rollbackFor = Exception.class)
    public InventoryDeductResponse deduct(InventoryDeductRequest request) {
        List<InventoryItemRequest> items = normalize(request.items());
        for (InventoryItemRequest item : items) {
            if (!tryRecordFlow(request.orderNo(), item, TYPE_DEDUCT)) {
                log.info("库存已扣减，跳过重复请求 orderNo={} productId={}", request.orderNo(), item.productId());
                continue;
            }
            deductOne(item);
        }
        log.info("库存扣减成功 orderNo={} items={}", request.orderNo(), items.size());
        return new InventoryDeductResponse(request.orderNo(), true, "扣减成功");
    }

    /**
     * 回滚：订单服务在下单失败时调用。
     * 幂等由两层保证：先校验该订单确实有 DEDUCT 流水（防伪造回补），
     * 再以 (order_no, product_id, type) 唯一索引拦住重复回补，重复调用不会二次加库存。
     */
    @Transactional(rollbackFor = Exception.class)
    public void rollback(InventoryDeductRequest request) {
        List<InventoryItemRequest> items = normalize(request.items());
        for (InventoryItemRequest item : items) {
            if (!hasDeductFlow(request.orderNo(), item.productId())) {
                log.warn("无扣减流水，跳过回滚 orderNo={} productId={}", request.orderNo(), item.productId());
                continue;
            }
            if (!tryRecordFlow(request.orderNo(), item, TYPE_ROLLBACK)) {
                log.info("库存已回滚，跳过重复请求 orderNo={} productId={}", request.orderNo(), item.productId());
                continue;
            }
            increaseOne(item);
        }
        log.info("库存回滚完成 orderNo={}", request.orderNo());
    }

    /** 聚合重复商品行 + 固定加锁顺序，见 {@link #deduct} 注释 */
    private List<InventoryItemRequest> normalize(List<InventoryItemRequest> items) {
        Map<Long, Integer> merged = new TreeMap<>();
        for (InventoryItemRequest item : items) {
            merged.merge(item.productId(), item.quantity(), Integer::sum);
        }
        return merged.entrySet().stream()
                .map(entry -> new InventoryItemRequest(entry.getKey(), entry.getValue()))
                .toList();
    }

    public InventoryResponse getByProductId(Long productId) {
        return cacheHelper
                .get(CacheKeys.inventory(productId), InventoryResponse.class)
                .orElseGet(() -> {
                    InventoryEntity inventory = findInventory(productId);
                    InventoryResponse response =
                            new InventoryResponse(productId, inventory.getAvailable(), inventory.getLocked());
                    cacheHelper.set(CacheKeys.inventory(productId), response, Duration.ofMinutes(5));
                    return response;
                });
    }

    /** 按订单号查流水：DEDUCT 与 ROLLBACK 都在，能直接看出这笔单扣了哪些商品、回补了几次 */
    public List<InventoryFlowResponse> findFlows(String orderNo) {
        return inventoryLogMapper
                .selectList(new LambdaQueryWrapper<InventoryLogEntity>()
                        .eq(InventoryLogEntity::getOrderNo, orderNo)
                        .orderByAsc(InventoryLogEntity::getId))
                .stream()
                .map(flow -> new InventoryFlowResponse(
                        flow.getOrderNo(),
                        flow.getProductId(),
                        flow.getQuantity(),
                        flow.getType(),
                        flow.getCreateTime()))
                .toList();
    }

    private void deductOne(InventoryItemRequest item) {
        for (int attempt = 0; attempt < MAX_RETRY; attempt++) {
            InventoryEntity inventory = findInventory(item.productId());
            if (inventory.getAvailable() < item.quantity()) {
                throw new BizException(
                        ErrorCode.INVENTORY_NOT_ENOUGH,
                        "商品 " + item.productId() + " 库存不足，剩余 " + inventory.getAvailable());
            }
            inventory.setAvailable(inventory.getAvailable() - item.quantity());
            if (inventoryMapper.updateById(inventory) > 0) {
                evictCacheAfterCommit(item.productId());
                return;
            }
        }
        throw new BizException(ErrorCode.CONFLICT, "库存扣减冲突，商品 " + item.productId() + " 请重试");
    }

    private void increaseOne(InventoryItemRequest item) {
        for (int attempt = 0; attempt < MAX_RETRY; attempt++) {
            InventoryEntity inventory = findInventory(item.productId());
            inventory.setAvailable(inventory.getAvailable() + item.quantity());
            if (inventoryMapper.updateById(inventory) > 0) {
                evictCacheAfterCommit(item.productId());
                return;
            }
        }
        throw new BizException(ErrorCode.CONFLICT, "库存回滚冲突，商品 " + item.productId());
    }

    /**
     * 缓存失效必须等事务提交后再做。在事务内就删，会出现这个窗口：
     * 删缓存 → 另一个读请求 miss 去查库（本事务未提交，读到旧值）→ 把旧值写回缓存 5 分钟 → 本事务提交。
     * 结果缓存里挂着旧库存，比不缓存更糟。提交后删只剩"多一次 miss"，方向是安全的。
     */
    private void evictCacheAfterCommit(Long productId) {
        String key = CacheKeys.inventory(productId);
        if (!TransactionSynchronizationManager.isSynchronizationActive()) {
            cacheHelper.delete(key);
            return;
        }
        TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
            @Override
            public void afterCommit() {
                cacheHelper.delete(key);
            }
        });
    }

    private InventoryEntity findInventory(Long productId) {
        InventoryEntity inventory = inventoryMapper.selectOne(
                new LambdaQueryWrapper<InventoryEntity>().eq(InventoryEntity::getProductId, productId));
        if (inventory == null) {
            throw new BizException(ErrorCode.INVENTORY_NOT_FOUND, "商品 " + productId + " 未配置库存");
        }
        return inventory;
    }

    /**
     * 写流水并借唯一索引做幂等闸门：插入成功说明本次是首次处理，返回 true；
     * 命中 (order_no, product_id, type) 唯一键说明已经处理过，返回 false 由调用方跳过。
     * 必须在改动库存之前调用，插入失败时整个事务回滚，流水与库存不会错位。
     */
    private boolean tryRecordFlow(String orderNo, InventoryItemRequest item, String type) {
        InventoryLogEntity logEntity = new InventoryLogEntity();
        logEntity.setOrderNo(orderNo);
        logEntity.setProductId(item.productId());
        logEntity.setQuantity(item.quantity());
        logEntity.setType(type);
        try {
            inventoryLogMapper.insert(logEntity);
            return true;
        } catch (DuplicateKeyException ex) {
            return false;
        }
    }

    private boolean hasDeductFlow(String orderNo, Long productId) {
        Long count = inventoryLogMapper.selectCount(new LambdaQueryWrapper<InventoryLogEntity>()
                .eq(InventoryLogEntity::getOrderNo, orderNo)
                .eq(InventoryLogEntity::getProductId, productId)
                .eq(InventoryLogEntity::getType, TYPE_DEDUCT));
        return count != null && count > 0;
    }
}
