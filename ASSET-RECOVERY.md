# 自备素材指南

不添加图片时会显示内置剪影和矢量背景。以下文件均为可选，项目不会下载或提取游戏资源。

## 最小配置

1. 在 `assets` 下建立 `saber` 目录，将自有的透明人物 PNG 命名为 `01-shirt.png`。
2. 如需替换夜晚背景，在 `assets/bg/hd/` 放入横向图片 `crossing-night.jpg`。
3. 运行 `python3 server.py`，在「皮肤设置」选择素材「自动」，刷新网页。使用「内置」可随时切回剪影。

## 自动场景的背景文件

以下图片都放在 `assets/bg/hd/` 下。只放自己需要的即可，缺少图片时会显示内置矢量场景。

| 地点 | 白天 | 黄昏 | 夜晚 |
| --- | --- | --- | --- |
| 初见街口 | `crossing-day.jpg` | `crossing-dusk.jpg` | `crossing-night.jpg` |
| 逛街 | `shopDay.png` | `shopDusk.png` | `shopNight.png` |
| 回家 | `homeDay.png` | `homeDusk.png` | `homeNight.png` |

请同时把「皮肤设置」中的「素材」和「场景」选为「自动」。刷新后发送「我们去逛街吧」或「回家了」检查效果。

## 表情与场景

半身图放到 `assets/saber/expr/bust/`，全身图放到 `assets/saber/expr/full/`。同一组图片应保持相同尺寸、透明边距与眼睛位置。

| 文件 | 神情 |
| --- | --- |
| normal.png | 平常 |
| smile.png | 微笑 |
| serious.png | 认真 |
| angry.png | 生气 |
| shy.png | 害羞 |
| surprised.png | 吃惊 |

建议先配好 normal.png。缺少某个表情时会回退到基础图。各服装、背景和眼线位置参数见 [manifest.json](assets/manifest.json)，路径均相对于 `assets/`。修改路径时使用本地 PNG 或 JPG，注意大小写。访问 [本机素材清单](http://127.0.0.1:8787/assets/manifest.json) 可检查识别结果，空字符串表示文件未找到。

请勿覆盖网页脚本或将未知来源的脚本放入素材目录。提交代码前检查 `git status`，勿强制添加被忽略的私人素材。
