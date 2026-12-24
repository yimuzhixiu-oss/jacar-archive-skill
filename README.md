# jacar-archive-skill

批量下载日本亚洲历史资料中心（JACAR / アジア歴史資料センター）史料并归档的 Agent Skill。

覆盖三馆：外務省外交史料館、防衛省防衛研究所、国立公文書館。既能按簿冊整批取，也能从一个单件链接反查它属于哪一冊。

给历史学研究者用：把「逐条点开 → 下载 → 改名 → 建目录 → 抄目录」压缩成一条命令。

## 覆盖范围

三个馆，按编号首字母区分：

| 馆 | 编号 | 取件方式 |
| --- | --- | --- |
| 外務省外交史料館 | `B0…` | 站内阅览页内嵌 PDF 直链 |
| 防衛省防衛研究所 | `C0…` | 与外務省完全一致，共用一套逻辑 |
| 国立公文書館 | `A0…` | 跳 `digital.archives.go.jp`；有整本 PDF 就下，只有逐页图就本地合成 |

三馆的检索页与详情页结构相同，差别只在「閲覧」按钮指向哪个域名——代码按链接分派，不按编号前缀，也不为国立单开分支。

## 适用场景

- 拿到一个检索页链接（`?fond=…`），想取其中的全部资料
- 拿到**单件**链接（`/das/meta/…`），想下它所属的整冊，或只下这一件
- 想按统一规则整理已下载的史料（命名不一致、缺元数据）
- 做近代日本对外关系史研究，需要某一簿冊的完整影像与著录信息

## 核心做法

全程纯 HTTP，不开浏览器、不抢占前台窗口：

| 环节 | 做法 |
| --- | --- |
| 检索页 | `GET /aj/search?fond={ref}&page=N`，解析静态 HTML |
| 材料清单 | 三步：建会话 → `/aj/ajax/search/csv` 取 id → `/aj/download` 拿 CSV |
| 著录信息 | `GET /das/meta/{ref}` |
| PDF（常规） | 阅览页内嵌 `najContentList` 给出直链，`GET` 返回 `application/pdf` |
| PDF（国立纯图片型） | 无预置 PDF，逐页取 IIIF 影像（`/full/{宽},/0/default.jpg`）本地合成，支持断点续传 |

识别一件属于哪个簿冊，靠详情页的「階層」：末级是簿冊（`C02031334100`），上级是容器节点（`CA0106000000`）。两者正则不重叠，不会认错。

资料编号统一为 12 位编号（1 位字母 + 11 位数字），如 `B03051171200`、`C02031334200`、`A0…`；输入不区分大小写。

## 安装

> **目录名必须是 `jacar-archive`**，不是仓库名 `jacar-archive-skill`。
> 技能名取自 `SKILL.md` 的 `name` 字段，目录名对不上会加载不到。

macOS / Linux：

```bash
git clone https://github.com/yimuzhixiu-oss/jacar-archive-skill.git \
  ~/.workbuddy/skills/jacar-archive
```

Windows（PowerShell）：

```powershell
git clone https://github.com/yimuzhixiu-oss/jacar-archive-skill.git `
  "$env:USERPROFILE\.workbuddy\skills\jacar-archive"
```

或者下载 zip 解压到同名目录。两种方式的差别：

| 方式 | 更新 | 说明 |
| --- | --- | --- |
| `git clone` | `git pull` | 推荐，改动可追溯 |
| zip 解压 | 重新下载覆盖 | 简单，但本地若有修改会被冲掉 |

Claude Code 等其他 agent 放到各自的 skills 目录即可，目录名同样保持 `jacar-archive`。

依赖：

```bash
pip install --user requests beautifulsoup4 Pillow
```

脚本跨平台：Windows 没有 `fcntl`，进程锁会自动切到 `msvcrt`，不需要额外安装任何东西。
输出统一按 UTF-8 处理，不会因控制台是 GBK 而报编码错误。

## 用法

```bash
S=~/.workbuddy/skills/jacar-archive/scripts/jacar.py

# 0. 设一次史料库根目录（之后就不用传路径了）
python3 $S config --root "/path/to/史料"

# 1. 体检（约 10 秒）
python3 $S probe B03051171200

# 2. 干跑，只出清单不动手
python3 $S plan <链接或fond号>

# 3. 确认后执行
python3 $S run --plan "…/.jacar/plan-B03051171200.json" --confirm

# 4. 只读检查
python3 $S verify
```

给的是**单件**（`/das/meta/…`）时，`plan` 会先说明它属于哪一冊、共几件，再要你定范围：

```bash
# 只下这一件
python3 $S plan C02031334200 --only-item --layers full

# 下它所属的整冊
python3 $S plan C02031334100 --whole-book --layers full
```

要新建目录时得定往上建几层，三选一：

```bash
--layers full    # 完整階層：館 / 系列 / 門 / 類 / 項 / 件名 / 簿冊
--layers 5       # 建到第 5 级
--layers book    # 只建簿冊一层
```

这几个问题不给参数就 `exit 2`，把选项打印出来等你选——不替你决定下多少、建几层。

`plan` 会自动在库里找该簿冊所属的「件名」目录，并在清单开头写明依据：

```
放置位置是这么定的：
  库根目录：/path/to/史料
  依据：簿冊标题第一段「露国革命一件」，库里「露國革命一件」只此一处
  命中：…/3項 歐羅巴、其他/露國革命一件
```

找不到唯一结果时会停下来列候选，不会自己猜。先看会定到哪而不产生文件：

```bash
python3 $S locate <链接或fond号>
```

库结构特殊时仍可手动指定，行为与旧版一致：

```bash
python3 $S plan <链接或fond号> --base "<件名级目录>"
```

把已下载的 PDF 改成正文命名（只重命名，不重下）：

```bash
python3 $S rename-pdfs --book "…/帝国ノ態度/第一巻"            # 预演
python3 $S rename-pdfs --book "…/帝国ノ態度/第一巻" --confirm  # 执行
```

## 命名规则

两套命名，各司其职：

| | 示例 | 目的 |
| --- | --- | --- |
| 文件夹 | `1.1本邦／１ 大正７年２月１０日から…` | `1.1 → 1.2 → 2.1` 的阅读顺序 |
| PDF | `本邦／１ 大正７年２月１０日から….pdf` | 与 JACAR 页面逐字对照 |

另外三条：

- **父项补零**：同册有 `2.1–2.4` 时，父项写成 `2.0` 而非 `2.`
- **全巻一册**：件名标题与册名相同时，PDF 直接放册目录，不再套一层
- **按册 profile**：规则推不出的例外（人工重编号等）写进 `references/profiles/{fond}.json`，不污染全局规则

详见 [references/naming-rules.md](references/naming-rules.md)。

## 已实测

| 馆 | 簿冊 | 条目 | 说明 |
| --- | --- | --- | --- |
| 外務省 | 帝国ノ態度 第一〜四巻 | 40 | 22 / 8 / 9 / 1 条，46 / 10 / 31 / 2.6 MB |
| 防衛省 | 永存書類乙輯第２類 第１冊補遺 | 3 | 单件入口与整冊两条路径均验证 |
| 国立 | 総理府本府関係審査録綴（５） | 3 | 1 / 95 / 34 页，纯图片型逐页合成 |
| 国立 | 民部官諸記録 | 1 | 有预置 PDF（百 MB 级） |

- 页数与页面「規模」逐条吻合
- 全库回归 19 簿冊 173 条：`L0 154 / L1 15 / L2 4 / DIFF 0`
- 重跑幂等：0 下载、全部跳过
- 逐页合成 34 页：4.2 MB、67 秒，合成件与原扫描页一致

离线单元测试（不依赖外网）：

```bash
python3 -m unittest discover -s tests -v
```

## 安全边界

- 不覆盖用户既有文件；冲突只报告
- 不删除任何已有内容
- 默认请求间隔 3 秒；`--delay 30` 完全遵守站点 `Crawl-delay`
- 私有史料库不会被上传，仓库只含代码与文档

## 许可

MIT，见 [LICENSE](LICENSE)。
