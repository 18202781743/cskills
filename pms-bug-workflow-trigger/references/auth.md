# 认证与本地状态

改名后仍使用原 pms-manager 的配置目录、密钥派生参数和会话缓存，无需迁移。

## 凭据解析顺序

```
0. 会话      PMS_SESSION（MULTICA_PMS_SESSION 有值时桥接到它，最高优先级，不落盘）
1. 临时兜底  PMS_COOKIE=zentaosid=...          （只用于本次运行，不落盘）
2. 系统 keyring  service=pms-cli-skill-auth，user=<base_url>:<账号>（与 pms-cli 共用，90 天过期）
3. 配置文件  ~/.config/pms-manager/config.json （0600，密码 Fernet 加密；仅 keyring 不可用时写）
4. 浏览器录入 pms auth login                   （局域网表单，成功后优先写 2，否则写 3）
```

最高优先级：`PMS_SESSION`（原始 zentaosid 或 `zentaosid=...`，不落盘）。
`MULTICA_PMS_SESSION` 有值时脚本会把它赋给 `PMS_SESSION`；`PMS_SESSION` 为空则按上面顺序回退。
账号密码**只能**网页录入（`pms auth login`），不支持环境变量或命令行传入。


`PMS_BASE_URL` 可覆盖站点（默认 `https://pms.uniontech.com`）。

登录实现：`POST /user-login.json`（`account/password/keepLogin=off/referer=/`），**失败只尝试一次**，
不重试、不猜密码（PMS 有失败锁定）。

## 浏览器录入（唯一允许的网页交互）

```bash
pms auth login                     # 绑 0.0.0.0，随机端口，打印若干局域网链接
pms auth login --host 127.0.0.1    # 仅本机（更安全）
pms auth login --timeout 900       # 链接与服务存活时长
```

- 一次性 token（`secrets.token_urlsafe(24)`）放在 URL 上，比较用 `compare_digest`。
- 页面提交时**当场登录 PMS 验证**；验证失败原地报错、不落盘、计入尝试次数（上限 5 次）。
- 成功后写配置 → 页面提示可关闭 → 服务 1 秒后退出；超时则自动关闭。
- 不记录请求体、不回显密码、`Cache-Control: no-store`、`X-Frame-Options: DENY`。
- 页面是 HTTP 明文经局域网，固定打印风险提示。

## 加密强度（诚实说明）

- 密钥 = `SHA256(machine-id : uid : pms-manager-v1)` → `Fernet`（AES-128-CBC + HMAC）。
- 密钥文件 `~/.config/pms-manager/key` 与配置分离，均 0600，目录 0700。
- 值在：防误看、防被拷走到别的机器（换机/换用户解不开，会要求重录）。
- 不值在：同机同用户的进程（含 root）可以解开。强隔离用系统 keyring：`pip install keyring`
  且有 SecretService（deepin-keyring/gnome-keyring）时自动启用，登录即写 keyring 并删除旧配置文件。
- keyring 账号名记在 `~/.config/pms-manager/keyring.json`（无密码）；缺失时按 `$USER` 查，
  因此 pms-cli 已存的密码可直接复用（兼容其旧明文格式）。过期视为无凭据，需重新 `pms auth login`。
- 缺少 `cryptography` 时不能写入加密配置，可使用系统 keyring 或已有会话。

## 会话缓存

`~/.cache/pms-manager/session.json`（0600）保存 `zentaosid`，用于**避免每次调用都登录**
（实测 PMS 对短时间重复登录会返回非 JSON 限流响应）。

- 每次使用前用 `my-profile.json` 校验，失效才重新登录一次。
- `pms auth logout` 会同时删除配置与会话缓存（`--purge` 连密钥一起删）。
- 缓存只属于本 skill，不读也不写其他工具的 cookie 文件。

## 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `未找到 PMS 凭据` | 各档都没有（或 keyring 密码已过期）：跑 `pms auth login` |
| `PMS 登录返回非 JSON` | 网关拦截或限流；等几分钟再试，别连点 |
| `连接 PMS 失败` | 内网 VPN/网络；脚本已 `trust_env=False` 绕过桌面代理 |
| `会话失效` | 自动单次重登；仍失败 `auth logout` 后重新录入 |
| 想确认用的是哪个账号 | `pms auth status`（显示来源、账号、姓名，不显示密码） |
