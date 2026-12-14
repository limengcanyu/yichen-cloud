package com.yichen.payment.job;

import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;
import org.springframework.stereotype.Component;

/**
 * 主动查单定时任务的门闩：能让"60 秒一轮的定时任务"临时停手，给手工轮次让出游标。
 *
 * <p>为什么需要它：游标 {@code yichen:payment:query:cursor} 是跨轮共享的，验证脚本要用几轮
 * 手工轮次证明"预算不够时轮到的是最老的单"，定时任务插进来跑一轮就把游标推走了，
 * "最老的 20 笔必须被查到"于是随机红——这类失败在 CI 上出现过两次，靠脚本侧加 sleep / 清游标
 * 只能降低概率。门闩把这件事实成确定性的：暂停之后定时任务进不来。
 *
 * <p>只管定时任务：手工接口 {@code POST /internal/payments/query/run} 走的是 runner，
 * 不经过这里，改完代码也不会把运维的手工轮次一起挡住。
 */
@Component
public class QueryJobGate {

    /** 暂停时等"正在跑的那一轮"收尾的上限。一轮被预算掐断在 20 秒内，留一倍余量 */
    private static final long WAIT_RUNNING_MILLIS = 40_000L;

    private static final long POLL_MILLIS = 50L;

    private final AtomicBoolean paused = new AtomicBoolean(false);

    private final AtomicBoolean running = new AtomicBoolean(false);

    private final AtomicLong skippedRounds = new AtomicLong();

    /** 本次暂停的起点（epoch millis），-1 表示没在暂停 */
    private final AtomicLong pauseStartedAt = new AtomicLong(-1L);

    /** 最近一次完整暂停的时长（秒），给复盘用："那次忘了恢复，停了 38 分钟" */
    private final AtomicLong lastPauseSeconds = new AtomicLong();

    /** 累计暂停次数 */
    private final AtomicLong pauseCount = new AtomicLong();

    /**
     * 定时任务每轮进来先过这道门。
     *
     * @return true 表示这一轮可以跑，跑完必须调 {@link #leave()}；false 表示这轮跳过
     */
    public boolean tryEnter() {
        if (!running.compareAndSet(false, true)) {
            skippedRounds.incrementAndGet();
            return false;
        }
        // 与 pause() 交错时以 paused 为准：宁可少跑一轮，也不要在暂停期间偷偷推一次游标
        if (paused.get()) {
            running.set(false);
            skippedRounds.incrementAndGet();
            return false;
        }
        return true;
    }

    public void leave() {
        running.set(false);
    }

    /**
     * 暂停定时任务，并等正在跑的那一轮收尾——放它跑完的话，它还会推一次游标。
     *
     * @return true 表示已经静止（暂停生效且没有轮次在跑）；false 表示等超时，可能还有一轮在跑
     */
    public boolean pause() {
        // 已经在暂停里就别重置起点：脚本重跑、运维手滑点两下，都不该把"已经停了多久"清零，
        // 也不该让暂停次数 +1
        if (!paused.getAndSet(true)) {
            pauseCount.incrementAndGet();
            pauseStartedAt.set(System.currentTimeMillis());
        }
        long deadline = System.currentTimeMillis() + WAIT_RUNNING_MILLIS;
        while (running.get() && System.currentTimeMillis() < deadline) {
            try {
                Thread.sleep(POLL_MILLIS);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
                return false;
            }
        }
        return !running.get();
    }

    public void resume() {
        if (paused.getAndSet(false)) {
            long started = pauseStartedAt.getAndSet(-1L);
            if (started > 0) {
                lastPauseSeconds.set(Math.max(0L, (System.currentTimeMillis() - started) / 1000L));
            }
        }
    }

    public boolean isPaused() {
        return paused.get();
    }

    public boolean isRunning() {
        return running.get();
    }

    /** 累计被门闩挡住的定时轮次数，给验证脚本判断"暂停真的拦到东西了" */
    public long skippedRounds() {
        return skippedRounds.get();
    }

    /**
     * 当前这次暂停已经持续了多少秒；没在暂停就是 0。
     *
     * <p>用 Gauge 直读它，看板上就是"已经停了 N 秒"，比只有一个 0/1 的 paused 更有信息量，
     * 告警也能按"停了多久"分级。
     */
    public long pausedSeconds() {
        long started = pauseStartedAt.get();
        if (!paused.get() || started <= 0) {
            return 0L;
        }
        return Math.max(0L, (System.currentTimeMillis() - started) / 1000L);
    }

    public long lastPauseSeconds() {
        return lastPauseSeconds.get();
    }

    public long pauseCount() {
        return pauseCount.get();
    }
}
