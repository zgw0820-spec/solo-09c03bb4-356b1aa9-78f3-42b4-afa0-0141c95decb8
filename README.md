# 雨水井点图层修复工具

雨水井点 Point Shapefile 图层损坏后，养护员仍需凭补测表上的**原记录号**找井。
本服务用 FastAPI 提供修复页：上传 `.shp` / `.shx` / `.dbf` 三件套，按 `.shx`
逐条定位几何记录并核对**记录号、形状类型、内容长度**，可修复的坏记录以
**Null Shape 占住原记录槽**，后续好点原样保留，`.dbf` 属性行与删除标记
（`*`）完全不动；文件级损坏则说明原因并拒绝导出。

## 修复与拒绝规则

### 逐条修复（记录级损坏 → Null Shape 占位）
- 记录头内容长度与索引登记长度不符；
- 记录号与按顺序应有的记录号不符；
- 形状类型非法，或点形状（Point=1 / PointM=21 / PointZ=11）的内容长度与类型不符；
- 记录被截断（记录头不完整、内容越过 `.shp` 物理结尾、起点已在文件外）。

占位记录保持原记录号，内容仅 4 字节 Null Shape；网页列出**不能恢复的原记录号及原因**。

### 拒绝导出（文件级损坏，HTTP 422，返回中文原因）
- `.shp` / `.shx` 魔数不是 9994，或版本号不是 1000；
- `.shp` 与 `.shx` 形状类型不一致；
- 索引物理长度与头声明不符、索引条目截断（不足 8 字节）；
- 索引条目偏移倒序或重叠、落入文件头、长度非法；
- `.dbf` 头/表体截断、字段描述区缺 `0x0D` 结束标记、表尾结构异常；
- 索引条目数与 `.dbf` 记录数不符。

### 常量内存
上传分块落盘；修复全程以 64 KiB 为单位流式读写，只保留上一条索引条目与
当前记录状态。**不可恢复记录清单按原记录号升序逐条写入 JSON Lines 文件**，
不驻留内存；查询与旧接口响应都按行流式输出。因此服务端内存占用既不随记录数
增长，也不随缺损条数增长（实测见文末）。修复完成后重读成品自检：新索引每条
偏移/长度必须与重建后的几何文件逐条吻合；自检通过才打包 ZIP，ZIP 再经条目
清单与 CRC 校验，全部成功才写入作业元数据并开放清单与下载，失败则返回原因。

## 接口

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/repair` | 默认 `issues=full`：**保持旧 JSON 结构**，`issues` 为按原记录号升序的完整数组，响应体按行流式生成 |
| `POST /api/repair?issues=summary` | 网页使用：返回汇总与 `repaired_count`（缺损总数），不内联数组，响应体不随缺损数变大 |
| `GET /api/jobs/{job_id}/issues?page=&page_size=` | 按原记录号升序分页，`page_size` 1–200；返回 `total/pages/has_prev/has_next`，直接跳页即传 `page` |
| `GET /api/jobs/{job_id}/download?base=` | 下载三件套 ZIP（仅自检与打包成功后开放） |
| `GET /api/jobs/{job_id}` | 作业状态 |

`summary` 模式额外返回 `issues_url` 与空 `issues` 数组，旧客户端仍按默认 `full`
行为拿完整数组。作业未成功（自检失败、打包失败、已过期）时，清单与下载返回
409/404 并说明原因。

## 目录结构

```
app/
  shapefile_repair.py   流式修复核心（无第三方依赖；问题清单落盘 JSONL）
  main.py               FastAPI 路由：上传、修复、分页清单、旧接口流式完整响应、ZIP
  static/index.html     单页前端（缺损总数、分页翻页、直接跳页、拒绝原因）
samples/
  generate_samples.py  样例生成器（纯标准库，流式写出大样例）
  data/                 构建/启动时生成（.gitignore 忽略）
tests/test_repair.py    16 项 pytest（含 3 万条常量内存、分页/跳页与 HTTP 全链路）
Dockerfile / docker-compose.yml / requirements.txt
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器构建时自动在 `samples/data/` 生成样例；作业目录使用命名卷
`repair_jobs`，结果保留 1 小时后自动清理。

### 本地运行

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python samples/generate_samples.py samples/data   # 生成样例
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 样例说明（samples/data/）

| 目录 | 内容 | 预期结果 |
| --- | --- | --- |
| `good/` | 6 个井点，第 4 行属性带删除标记 | 全部通过，几何逐字节不变 |
| `middle_bad/` | 第 3 点形状类型与长度损坏 | 第 3 条 Null 占位，其余好点保留 |
| `tail_truncated/` | `.shp` 尾部 2 条记录被截断 | 第 5、6 条 Null 占位 |
| `bad_magic/` | `.shp`/`.shx` 头魔数被破坏 | 拒绝导出并说明魔数错误 |
| `bad_overlap/` | 索引第 4 条偏移倒序（测试用） | 拒绝导出 |
| `dbf_truncated/` | 属性表尾部截断（测试用） | 拒绝导出 |
| `small_1000/` | 索引 1,000 条、属性 1,000 条，几何只剩前 6 条 | 994 条 Null 占位，清单 7–1000 可翻页 |
| `large_250000/` | 索引 250,000 条、属性 250,000 条，几何只剩前 6 条 | 249,994 条 Null 占位，清单 7–250000 可翻页 |

下载产物为 ZIP，内含同名 `.shp` / `.shx` / `.dbf` 三件套。

## 实测结果（本机 Python 3.11，uvicorn 单进程实跑）

- 16 项 pytest 全部通过；HTTP 端到端：两套大样例 200，`page_size=97` 翻页与
  跳页（第 1、2、末页、越界页）记录号严格按原记录号升序；旧接口默认模式返回
  完整 994/249,994 条数组；魔数错误、索引倒序、属性表截断均 422 并返回中文原因。
- 成品 ZIP 独立重读：索引偏移/长度与几何文件逐条吻合，文件头长度与物理长度
  一致，`.dbf` 长度等于头 + 行数 × 行宽 + EOF。
- 自检失败与 ZIP 校验失败均返回原因，作业不写成功元数据，清单与下载 409。
- 常量内存（核心 `tracemalloc` 峰值 Python 堆，25 万条全缺损）：
  145.6 KiB，与 1,000 条时的 44.4 KiB 同量级。
- 端到端峰值 RSS（单进程 uvicorn，从启动到旧接口完整响应结束，`VmHWM` 增量，
  各跑 3 次）：

  | 样例 | RSS 增量 | 响应体 | 耗时 |
  | --- | --- | --- | --- |
  | `small_1000` | 0.73 / 0.80（两次复测） | 96.6 KiB | 0.03–0.06 s |
  | `large_250000` | 4.48 / 4.75（两次复测）；首轮 3 次 4.53 / 4.61 / 4.53 | 24.9 MiB | 2.8–3.8 s |

  两套样例峰值 RSS 相差约 3.7–3.9 MiB，远低于 16 MiB 上限。

## 已知边界（余项）

- 仅支持点族图层（Point / PointM / PointZ）；线、面图层不在范围内。
- `.dbf` 按 dBASE III/IV/VFP 常见结构校验，不解析备忘录（`.fpt`）等附属文件。
- 输出保留原文件头的包围盒（bbox）字段，不按保留点重算；包围盒可能略大于实际数据范围，不影响记录定位与重读。
- 本环境无 Docker 守护进程，`docker-compose.yml` 仅通过 YAML 解析与配置核对
  （已修正卷挂载语法），`Dockerfile` 仅静态核对，**未做真实容器构建**；
  本地以 uvicorn 单进程完成等价实测。
- 分页查询按 JSON Lines 行序顺序扫描到目标页；25 万条末页查询约需数十毫秒，
  未建额外索引（清单本身按记录号有序）。
- `POST /api/repair` 默认返回完整数组时响应体随缺损数增长（25 万条约 24.9 MiB），
  但服务端内存仍为常量；网页使用 `issues=summary` + 分页接口，避免该流量。
