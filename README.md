# Jotting

一些实用小工具。

---

- **[setup-zsh.sh](setup-zsh.sh)** — Zsh 环境一键配置脚本，兼容 macOS / Linux。安装 zsh、Oh My Zsh、插件、eza/yazi/trash-cli/opencode 等工具，自动迁移旧配置。

- **[cpu_benchmark.py](cpu_benchmark.py)** — 单核 CPU 性能测试，纯标准库。9 项测试覆盖整数、浮点、质数筛、矩阵乘、SHA-256 等场景。

- **[generate_report.py](generate_report.py)** — 从 Git 仓库拉取指定时间范围内的提交，生成 Obsidian 风格的周报/报告，含总结区和详细列表。

- **[compare_2folder_diff.py](compare_2folder_diff.py)** — 多线程递归比较两个文件夹，输出差异报告。
  ```bash
  python compare_2folder_diff.py <目录A> <目录B>
  ```

- **[screenshot_to_bill.py](screenshot_to_bill.py)** — 校园卡交易截图转成一羽记账的 13 列 CSV，可用 Excel 打开。
  ```bash
  pip install rapidocr_onnxruntime opencv-python pillow
  python screenshot_to_bill.py --out 账单.csv 截图1.jpg 截图2.jpg
  python screenshot_to_bill.py --dir ./截图目录 --out 账单.csv --report 核对说明.txt
  python screenshot_to_bill.py --existing 旧账单.csv --out 补全账单.csv 新截图.jpg
  ```
  - 分类配置在 `CONFIG`：已加入丁香园、荷园、寓园、清青快餐；未知地点使用默认分类并提示确认。
  - 长截图自动分段识别，保留原始秒数。相同时间、地点、金额及余额的重叠记录去重；同分钟不同秒、不同余额的交易保留。
  - 检查截图内及不重叠页面之间的余额变化。缺列、非法日期、负金额、识别失败等情况会提示，不猜测退款或修补金额。
  - 输出 CSV 已存在时自动合并，旧行的分类、账户、备注、标签等字段原样保留，只追加未匹配的新行；发生变更前自动备份，并以临时文件完成替换。重复运行且没有新增时不会重写原文件。
  - 旧版账单只有分钟精度时，如果同一分钟有多笔候选，程序会保留旧行、暂不追加该组并提示人工核对，避免覆盖标签或重复记账。
  - 合并要求 UTF-8 的模板 CSV，不能直接读取 `.xlsx`。匹配依据为日期时间、类型、金额、地点；手动改变这些匹配字段后，需要核对是否重复。

  运行回归测试：`python -m unittest discover -s tests -v`。

---

[MIT](LICENSE)
