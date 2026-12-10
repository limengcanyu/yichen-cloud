package com.yichen.common.core.api;

import java.util.List;

/**
 * 统一分页响应，避免各服务自己拼 "total/list/pageNum"。
 */
public record PageResult<T>(List<T> records, long total, long pageNum, long pageSize) {

    public static <T> PageResult<T> of(List<T> records, long total, long pageNum, long pageSize) {
        return new PageResult<>(records == null ? List.of() : records, total, pageNum, pageSize);
    }

    public static <T> PageResult<T> empty(long pageNum, long pageSize) {
        return new PageResult<>(List.of(), 0L, pageNum, pageSize);
    }
}
