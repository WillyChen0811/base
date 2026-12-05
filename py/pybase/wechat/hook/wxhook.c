/* wxhook.c —— interpose CCKeyDerivationPBKDF 的最小化取钥 dylib。
 *
 * 参考 wang2032/wechat-macos-reverse (MIT) 的 tools/wxhook_dylib.c：微信把账号主密钥
 * 当 CommonCrypto 的 PBKDF2 口令参数传入（SDK 头文件里没写的隐藏首参），用 dyld
 * `__interpose` 段拦这一路调用即可原样拿到参数。
 *
 * 比参考版本更克制的地方：
 *   - 只认微信库口令的真实特征：rounds == 256000 且 prf == SHA512 且
 *     passwordLen == 32（微信自己还有一次 rounds=2 的二级派生，不是账号主密钥，
 *     不记）；
 *   - 只写一个由环境变量 PYBASE_WXKEY_OUT 指定的文件，以 0600 打开；没给这个
 *     环境变量就什么都不写——不回落 /tmp，不写 stderr；
 *   - 只记这一次调用的 pw（口令）和 salt 的十六进制，不记派生结果（derivedKey）；
 *   - 真函数照常调用，返回值原样交还，不改变微信本身的行为。
 *
 * 编译：clang -O2 -arch arm64e -dynamiclib -o wxhook.dylib wxhook.c \
 *       -framework CoreFoundation（微信主程序是 arm64e，interpose 要求同架构）。
 */
#include <CommonCrypto/CommonKeyDerivation.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define WX_ROUNDS 256000u
#define WX_PRF    kCCPRFHmacAlgSHA512
#define WX_PWLEN  32u
#define WX_SALT_MAX 256u

static void hexcat(char *out, const unsigned char *b, size_t n) {
    static const char *d = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        out[2 * i] = d[b[i] >> 4];
        out[2 * i + 1] = d[b[i] & 15];
    }
    out[2 * n] = 0;
}

typedef int (*pbkdf_fn_t)(CCPBKDFAlgorithm, const char *, size_t, const uint8_t *, size_t,
                          CCPseudoRandomAlgorithm, unsigned, uint8_t *, size_t);

static int my_pbkdf(CCPBKDFAlgorithm algorithm,
                     const char *password, size_t passwordLen,
                     const uint8_t *salt, size_t saltLen,
                     CCPseudoRandomAlgorithm prf, unsigned rounds,
                     uint8_t *derivedKey, size_t derivedKeyLen);

/* interposers[0].replacee 是真函数地址，dyld 不会对它重新绑定 */
static const struct { const void *replacement; const void *replacee; } interposers[]
    __attribute__((section("__DATA,__interpose"))) __attribute__((used)) = {
    { (const void *)my_pbkdf, (const void *)CCKeyDerivationPBKDF },
};

static int my_pbkdf(CCPBKDFAlgorithm algorithm,
                     const char *password, size_t passwordLen,
                     const uint8_t *salt, size_t saltLen,
                     CCPseudoRandomAlgorithm prf, unsigned rounds,
                     uint8_t *derivedKey, size_t derivedKeyLen) {
    pbkdf_fn_t real = (pbkdf_fn_t)interposers[0].replacee;
    int r = real(algorithm, password, passwordLen, salt, saltLen, prf, rounds, derivedKey, derivedKeyLen);

    if (rounds == WX_ROUNDS && prf == WX_PRF && passwordLen == WX_PWLEN) {
        const char *out_path = getenv("PYBASE_WXKEY_OUT");
        if (out_path && out_path[0]) {
            int fd = open(out_path, O_WRONLY | O_CREAT | O_APPEND, 0600);
            if (fd >= 0) {
                char pw_hex[2 * WX_PWLEN + 1];
                char salt_hex[2 * WX_SALT_MAX + 1];
                size_t salt_n = saltLen < WX_SALT_MAX ? saltLen : WX_SALT_MAX;
                hexcat(pw_hex, (const unsigned char *)password, WX_PWLEN);
                hexcat(salt_hex, salt, salt_n);
                char line[4 * WX_SALT_MAX];
                int n = snprintf(line, sizeof(line), "pw=%s salt=%s\n", pw_hex, salt_hex);
                if (n > 0) {
                    write(fd, line, (size_t)n);
                }
                close(fd);
            }
        }
    }
    return r;
}
