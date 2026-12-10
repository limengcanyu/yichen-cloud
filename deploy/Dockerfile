# 运行镜像：只装 jar，不在镜像里跑 Maven
#
# 编译留给宿主机，因为 7 个服务共用一套父子工程：
# 在镜像里各跑一次 mvn 会把依赖下载 7 遍，构建慢且失败时无从下手。
# 所以约定顺序是 mvn package 之后 docker compose build。
FROM eclipse-temurin:21-jre

# 构建上下文是各服务自己的模块目录，jar 就在它的 target 下
ARG JAR_FILE=target/*.jar

WORKDIR /app
COPY ${JAR_FILE} app.jar

# 内存按 7 个服务同机运行来给：每个 -Xmx320m，加上元空间与栈约 450m
ENV JAVA_OPTS="-Xms128m -Xmx320m -Duser.timezone=Asia/Shanghai" \
    TZ=Asia/Shanghai

EXPOSE 8080

# exec 让 java 成为 1 号进程，docker stop 的 SIGTERM 才能直接送到 JVM
ENTRYPOINT ["sh", "-c", "exec java $JAVA_OPTS -jar /app/app.jar"]