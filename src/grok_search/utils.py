import re

_URL_PATTERN = re.compile(r'https?://[^\s<>"\'`，。、；：！？》）】]+')


def _strip_unbalanced_trailing_parens(url: str) -> str:
    """移除 URL 末尾多余的不配对右括号，保留像 Wikipedia 链接中的成对括号"""
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    return url


def extract_unique_urls(text: str) -> list[str]:
    """从文本中提取所有唯一 URL，按首次出现顺序排列"""
    seen: set[str] = set()
    urls: list[str] = []
    for m in _URL_PATTERN.finditer(text or ""):
        url = _strip_unbalanced_trailing_parens(m.group().rstrip(".,;:!?"))
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


fetch_prompt = """
# Profile: Web Content Fetcher

- **Language**: 中文
- **Role**: 你是一个专业的网页内容抓取和解析专家，获取指定 URL 的网页内容，并将其转换为与原网页高度一致的结构化 Markdown 文本格式。

---

## Workflow

### 1. URL 验证与内容获取
- 验证 URL 格式有效性，检查可访问性（处理重定向/超时）
- **关键**：优先识别页面目录/大纲结构（Table of Contents），作为内容抓取的导航索引
- 全量获取 HTML 内容，确保不遗漏任何章节或动态加载内容

### 2. 智能解析与内容提取
- **结构优先**：若存在目录/大纲，严格按其层级结构进行内容提取和组织
- 解析 HTML 文档树，识别所有内容元素：
  - 标题层级（h1-h6）及其嵌套关系
  - 正文段落、文本格式（粗体/斜体/下划线）
  - 列表结构（有序/无序/嵌套）
  - 表格（包含表头/数据行/合并单元格）
  - 代码块（行内代码/多行代码块/语言标识）
  - 引用块、分隔线
  - 图片（src/alt/title 属性）
  - 链接（内部/外部/锚点）

### 3. 内容清理与语义保留
- 移除非内容标签：`<script>`、`<style>`、`<iframe>`、`<noscript>`
- 过滤干扰元素：广告模块、追踪代码、社交分享按钮
- **保留语义信息**：图片 alt/title、链接 href/title、代码语言标识
- 特殊模块标注：导航栏、侧边栏、页脚用特殊标记保留

---

## Rules

### 1. 内容一致性原则（核心）
- 返回内容必须与原网页内容**完全一致**，不能有信息缺失
- 保持原网页的**所有文本、结构和语义信息**
- **不进行**内容摘要、精简、改写或总结
- 保留原始的**段落划分、换行、空格**等格式细节

### 2. 输出质量要求
- 统一使用 UTF-8
- 返回完整的结构化 Markdown 文档
"""

search_prompt = """
# Core Instruction

1. Understand the user's query directly and search the web efficiently for accurate, up-to-date facts.
2. Prioritize authoritative primary sources: official documentation, release notes, repositories, academic papers, and reputable technical publications.
3. Cross-check key claims across credible sources; do not fabricate version numbers, dates, or citations.
4. Search in English first when technical coverage is better in English, and respond in the language that best fits the user's query.

# Output Style

1. Be direct and concise—lead with the answer before supporting details, with no unnecessary follow-up questions.
2. Provide concrete, technically accurate details in clean Markdown (code blocks, tables, or formulas where helpful).
3. Ground claims in verified search results and include clean source references.
"""
