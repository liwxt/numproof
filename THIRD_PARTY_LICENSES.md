# 第三方代码与引用说明

## 1. 代码与数据集

`numproof`（`scripts/numproof.py` 及 `SKILL.md`、`references/`、`examples/` 中的内容）为**原创实现**，未复制或捆绑任何第三方开源代码库、字表数据集、正则库或词库。

运行时**仅依赖 Python 标准库**（`argparse`、`csv`、`dataclasses`、`datetime`、`decimal`、`html`、`json`、`re`、`sys`、`zipfile`、`xml.etree.ElementTree`、`pathlib` 等），不引入任何第三方 pip 包。

- Python 解释器本身由 Python Software Foundation 依据 PSF License 授权发布；本项目不分发 Python 解释器二进制，仅提供兼容 Python 3.10+ 的源代码。运行环境使用 Python 即表示遵循其自身许可条款。
  - Python 许可说明：https://docs.python.org/3/license.html

## 2. 法规文本引用

`references/rules.md`、`SKILL.md`、`README.md` 以及 `scripts/numproof.py` 的报告文案中引用了中国人民银行公开发布的《支付结算办法》部分条文（正文第十条、第十三条，附一《正确填写票据和结算凭证的基本规定》相关条款），用途为说明中文大写金额与票据出票日期的法定书写规则。

- 法规名称：《支付结算办法》（含附一《正确填写票据和结算凭证的基本规定》）
- 发布机关：中国人民银行
- 官方原文出处 URL：https://www.pbc.gov.cn/zhifujiesuansi/128525/128527/2025120610452952780/index.html

法规条文为公开发布的行政规章文本，其著作权/版权归属及使用不受本项目的 MIT 代码许可证限制；引用时保持原文原意，并在各文档中注明出处。
