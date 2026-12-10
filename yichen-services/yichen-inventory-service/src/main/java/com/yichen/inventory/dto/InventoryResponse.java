package com.yichen.inventory.dto;

public record InventoryResponse(Long productId, Integer available, Integer locked) {}
