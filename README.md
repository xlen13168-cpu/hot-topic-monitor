# 热点选题监控器（v0.3 · 云端自动运行 + Gemini API）

每天北京时间 **08:30** 和 **18:00** 在云端（GitHub Actions）自动抓取国内 + 全球热榜，使用 **Gemini API** 批量意译和视频选题打分，自动发布在线双语网页看板（GitHub Pages）与 Obsidian 选题文档，**完全不依赖本机电脑开机**。

## 覆盖平台

| 地区 | 平台 | 内容 |
|---|---|---|
| 国内 | 抖音 / B站 / 知乎 | 热搜词、热门视频（播放/赞/评）、热榜问题 |
| 全球 | X / Hacker News / GitHub Trending / Product Hunt / Reddit / Google Trends | 美区热搜、科技首页热榜、飙升开源项目、新品榜、AI 社区热帖、搜索飙升 |

## 怎么用

- **在线双语看板**（手机 / 电脑浏览器直接点开）：`https://xlen13168-cpu.github.io/hot-topic-monitor/`
- **云端定时运行**：`.github/workflows/daily.yml` 每天 08:30 / 18:00（北京时间）自动运行，也可在 GitHub Actions 页面点 **Run workflow** 随时手动跑一次。
- **本地运行**（在项目根目录配置 `.env` 后）：
  ```bash
  python3 monitor.py                  # 有 GEMINI_API_KEY 自动走 Gemini API，无则回退本机 Ollama
  python3 monitor.py --cloud          # 启用 Reddit + Google Trends 并输出到 docs/index.html 与 obsidian_out/
  python3 monitor.py --rebuild-views  # 免抓榜，重建看板与报告
  ```

## 配置

- `.env`（已加入 `.gitignore`，切勿提交）：
  - `GEMINI_API_KEY`：Google AI Studio / Pro 赠送额度生成的 API Key（云端运行时配置在 GitHub Repository Secrets 中）
  - `GEMINI_MODEL`（可选）：覆盖默认打分/翻译模型
  - `OBSIDIAN_OUTPUT_DIR`（可选）：本机 Obsidian 输出路径
- `config.json`：调整 `account_profile`（账号定位）、`track_keywords`（中英文赛道词）和各平台抓取条数。
