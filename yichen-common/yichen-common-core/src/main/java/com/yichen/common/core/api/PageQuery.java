package com.yichen.common.core.api;

/**
 * 分页入参。对页码与页大小做兜底，防止调用方传入 pageSize=100000 打垮数据库。
 */
public record PageQuery(Integer pageNum, Integer pageSize) {

    private static final int DEFAULT_PAGE_NUM = 1;
    private static final int DEFAULT_PAGE_SIZE = 10;
    private static final int MAX_PAGE_SIZE = 200;

    public PageQuery {
        pageNum = (pageNum == null || pageNum < 1) ? DEFAULT_PAGE_NUM : pageNum;
        pageSize = (pageSize == null || pageSize < 1) ? DEFAULT_PAGE_SIZE : Math.min(pageSize, MAX_PAGE_SIZE);
    }

    public static PageQuery of(Integer pageNum, Integer pageSize) {
        return new PageQuery(pageNum, pageSize);
    }

    public static PageQuery defaultPage() {
        return new PageQuery(DEFAULT_PAGE_NUM, DEFAULT_PAGE_SIZE);
    }
}
