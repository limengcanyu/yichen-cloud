package com.yichen.common.security.jwt;

import com.nimbusds.jose.jwk.source.ImmutableSecret;
import com.yichen.common.core.context.LoginUser;
import com.yichen.common.security.config.JwtProperties;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import javax.crypto.SecretKey;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.JwsHeader;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.JwtClaimsSet;
import org.springframework.security.oauth2.jwt.JwtDecoder;
import org.springframework.security.oauth2.jwt.JwtEncoder;
import org.springframework.security.oauth2.jwt.JwtEncoderParameters;
import org.springframework.security.oauth2.jwt.JwtValidators;
import org.springframework.security.oauth2.jwt.NimbusJwtDecoder;
import org.springframework.security.oauth2.jwt.NimbusJwtEncoder;

/**
 * JWT 签发/解析的唯一入口。网关、认证服务、业务服务统一使用，保证算法与 claims 结构一致。
 * 使用对称密钥（HS256）以简化骨架部署；切换 RS256 时只需替换此处 KeySource 与 JwtDecoder。
 */
public class JwtTokenService {

    public static final String CLAIM_USERNAME = "username";
    public static final String CLAIM_ROLES = "roles";

    private final JwtProperties properties;
    private final JwtEncoder encoder;
    private final JwtDecoder decoder;

    public JwtTokenService(JwtProperties properties) {
        this.properties = properties;
        SecretKey key = new SecretKeySpec(properties.decodedSecret(), "HmacSHA256");
        this.encoder = new NimbusJwtEncoder(new ImmutableSecret<>(key));
        NimbusJwtDecoder nimbusJwtDecoder = NimbusJwtDecoder.withSecretKey(key)
                .macAlgorithm(MacAlgorithm.HS256)
                .build();
        nimbusJwtDecoder.setJwtValidator(JwtValidators.createDefaultWithIssuer(properties.getIssuer()));
        this.decoder = nimbusJwtDecoder;
    }

    /**
     * 签发访问令牌。claims 只放鉴权必需信息，业务信息由服务端按 userId 查询，避免令牌膨胀。
     */
    public String issueAccessToken(LoginUser loginUser) {
        Instant now = Instant.now();
        List<String> roles = loginUser.roles();
        JwtClaimsSet claims = JwtClaimsSet.builder()
                .id(UUID.randomUUID().toString())
                .issuer(properties.getIssuer())
                .subject(String.valueOf(loginUser.userId()))
                .issuedAt(now)
                .expiresAt(now.plus(properties.getAccessTokenTtl()))
                .claim(CLAIM_USERNAME, loginUser.username())
                .claim(CLAIM_ROLES, roles)
                .build();
        JwsHeader header = JwsHeader.with(MacAlgorithm.HS256).build();
        return encoder.encode(JwtEncoderParameters.from(header, claims)).getTokenValue();
    }

    public Jwt decode(String token) {
        return decoder.decode(token);
    }

    public JwtDecoder jwtDecoder() {
        return decoder;
    }

    public long accessTokenTtlSeconds() {
        return properties.getAccessTokenTtl().toSeconds();
    }

    public long refreshTokenTtlSeconds() {
        return properties.getRefreshTokenTtl().toSeconds();
    }

    /**
     * 把已验签的 JWT 还原为登录用户。role 声明缺失时返回空列表，调用方按需补充默认角色。
     */
    public LoginUser toLoginUser(Jwt jwt) {
        String username = jwt.getClaimAsString(CLAIM_USERNAME);
        List<String> roles = jwt.getClaimAsStringList(CLAIM_ROLES);
        return new LoginUser(Long.valueOf(jwt.getSubject()), username, roles);
    }
}
