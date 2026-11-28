# 人声检测标注校对台（Flask + SQLite）

评测人声检测时，**漏标的片段不能当成无人声**。本工具把两名标注员的 CSV 对齐到
同一时间轴：双方一致直接采用，有分歧由审核员裁决，缺一方仍算缺标；全段都有
确定标签后才导出按时间排列的金标 CSV。

## 规则约定

- 区间均为 `[start_ms, end_ms)`：含起点、不含终点，单位毫秒。
- 同一标注员的区间不得重叠，也不得超出录音时长；未覆盖的位置即「缺标」。
- CSV 每行 `start_ms,end_ms,label`，label 取 `有人声/无人声`（也兼容 `voice/silence`），首行可带表头。
- 时间轴切片：取两侧所有区间端点（含 `0` 与录音时长）排序，相邻端点之间为一个最小切片，切片内两侧标签恒定。
  - `agreed`：两侧都标且标签一致 → 自动采用；
  - `conflict`：两侧都标但标签不同 → 审核员裁决；
  - `missing`：任一侧缺标 → 仍算缺标，无确定标签，**不会被当作无人声**。

## 换表与裁决的保留/作废语义

`adjudication` 表保存每个裁决区间及其裁决时两侧的**原判快照** `basis_a/basis_b`。
更换任一标注员的表时：

1. 新表先完整校验（非法则整体回滚，原标注、裁决不变）；
2. 在新时间轴上重算切片，对每个新的分歧切片，若与某条旧有效裁决存在交集
   **且该切片上 A/B 双侧原判与裁决快照完全相同**，则交集部分保留原裁决（区间被切开也只保留原判未变的部分）；
3. 旧有效裁决统一置为作废（`active=0`，记原因与时间），保留部分以新区间重新落库；
4. **作废的裁决不会因为之后把原判改回而恢复**——恢复只会重新产生待裁分歧。
5. 每次换表对应侧版本号 +1。页面表单隐藏当前 `version_a/version_b`；
   表已换新后，旧页面的裁决/换表提交因版本不匹配一律退回，提示刷新。

## 金标 CSV

- 只有每个切片都有确定标签（无待裁分歧、无缺标）时，详情页才出现下载入口；接口侧同样拦截。
- 导出时按时间排列，并把相邻且标签相同的切片合并；带 UTF-8 BOM，方便 Excel 打开。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

SQLite 数据保存在命名卷 `vad_data`（容器内 `/app/data/vad.sqlite3`）。

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python wsgi.py            # http://localhost:5000，数据默认在 ./data/vad.sqlite3
# 手工冒烟（另开终端）：
bash scripts/smoke.sh
```

首页可点「载入内置示例数据」一键生成 10000ms 的示例任务，直接试换表与裁决。
`samples/` 下另附 `a_v2_split.csv`（切开分歧区间）、`a_v3_restore.csv`（换回原表）、
`b_v2_full.csv`（补全 B 表）用于验证保留/作废/不恢复语义。

## 自测

```bash
python -m unittest discover -s tests -v
```

覆盖：CSV 解析与各类非法输入、切片三态（缺标不产生标签）、裁决及原判快照、
换表切开后部分保留、依据变化即作废、作废不随原判改回恢复、旧版本提交退回、
无效表不改原数据、金标门禁与相邻同标签合并（共 30 个用例，含 HTTP 端到端）。

## 目录结构

```
app/            Flask 应用（db 建表 / models 领域逻辑 / routes 路由 / templates 模板）
samples/        内置示例 CSV
scripts/        手工冒烟脚本
tests/          单元与 HTTP 自测
Dockerfile, docker-compose.yml, requirements.txt, wsgi.py
```
