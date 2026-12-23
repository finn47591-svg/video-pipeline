# 视频生产管线


一句话：一条命令出片，14项自动校验（13类，loudness_lufs含两条），失败定位单独重跑。


## 结果（真实运行）
- 文案→配音对齐→动画渲染→字幕→封面→发布包全流程
- 35个候选工具逐个审计，装好的逐个冒烟测试，6个装不上写明原因


## 怎么跑
```bash
python pipeline.py examples/sample-empty-city.json --out out/<slug> --dry-run   # 先校验
python pipeline.py examples/sample-empty-city.json --out out/<slug>             # 出片
python check.py out/<slug>/<slug>.mp4 --expect-duration 60-90       # 验收
```


## 我做的 vs AI做的
- 我：定14项校验规则（13类，loudness_lufs含两条）、工具取舍、选题与发布规格
- AI：渲染与编排代码（AI生成，我审核修改）


## 已知问题
- 简笔动画精细度不如逐帧动漫
- 540p放大文字略软
