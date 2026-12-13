package com.yichen.api.dto;

import java.util.List;

/**
 * 库存回补结果。
 *
 * <p>回补以 DEDUCT 流水里记录的扣减数量为准，不信任调用方传的数量——订单明细被改过、或者历史数据
 * 本身就对不上时，按请求数量加回去会凭空多出货。返回值把"跳过了什么、纠正了什么"显式带出来，
 * 避免订单侧只看到一个 200 就认为所有商品都补回去了。
 *
 * @param orderNo 订单号
 * @param released 真正加回库存的商品数
 * @param skipped 没有 DEDUCT 流水、跳过回补的商品数（说明这单没扣过这件，不补才是对的）
 * @param adjusted 明细数量与流水数量不一致、已按流水数量回补的商品数
 * @param skippedProducts 被跳过的商品 ID
 * @param adjustedProducts 数量被纠正过的商品 ID
 */
public record InventoryRollbackResponse(
        String orderNo,
        int released,
        int skipped,
        int adjusted,
        List<Long> skippedProducts,
        List<Long> adjustedProducts) {}
