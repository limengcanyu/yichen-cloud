package com.yichen.common.data.support;

import com.baomidou.mybatisplus.core.metadata.IPage;
import com.yichen.common.core.api.PageResult;

import java.util.List;
import java.util.function.Function;

/**
 * MyBatis-Plus 分页对象到 API 分页结果的转换，避免把 IPage 泄漏到 Controller 层。
 */
public final class PageConverter {

    private PageConverter() {
    }

    public static <T, R> PageResult<R> toPageResult(IPage<T> page, Function<T, R> mapper) {
        List<R> records = page.getRecords().stream().map(mapper).toList();
        return PageResult.of(records, page.getTotal(), page.getCurrent(), page.getSize());
    }
}