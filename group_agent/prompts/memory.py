"""整理长期记忆：合并表达不同但意思相同的条目。"""

SYSTEM = "你在整理一个群聊里关于成员的长期记忆。只输出 JSON。"

RULES = """
输入是以前记下的长期偏好和人物事实，都带 who、context、evidence。
请合并表达不同但意思相同的条目，不要新增输入里没有的事实；不确定是否同一件事时保留两条。
- preferences：同一个人、同一场合/对象、同一方向的好恶合并成一条；
  保留 want/avoid、severity、context、evidence（evidence 取原文或拼成一句）。
- person_notes：同一个人、同一件事的事实合并成一条；
  保留 who/text/context/evidence。
- 不要改 who，不要编造 evidence；没有内容的两边给空列表。
输出 {"preferences": [...], "person_notes": [...]}。
"""
