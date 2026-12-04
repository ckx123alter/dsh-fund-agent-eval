"""Find a question in the selected run before reading any scoring evidence."""
import re
import unicodedata

from case_results import read_case_result
from eval_store import MissingRecord


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


def literal_term(text):
    def boundary(char):
        if char.isdigit():
            return r"\d"
        return "[a-z]" if "a" <= char <= "z" else ""

    left, right = boundary(text[0]), boundary(text[-1])
    return (f"(?<!{left})" if left else "") + re.escape(text) + (f"(?!{right})" if right else "")


def search_candidates(con, run, keywords):
    phrase = normalize(keywords)
    if not phrase:
        return []
    patterns = [literal_term(term) for term in phrase.split()]
    exact = re.compile(r" *".join(patterns))
    terms = [re.compile(term) for term in dict.fromkeys(patterns)]
    compact = phrase.replace(" ", "")
    distinctive = len(compact) == 6 if compact.isdecimal() else len(compact) >= 4
    # Allow approximate Chinese wording only as a candidate requiring confirmation.
    pairs = set(zip(phrase, phrase[1:])) if re.fullmatch(r"[\u3400-\u9fff]{4,32}", phrase) else set()
    rows = con.execute("""SELECT c.id,c.question FROM runs r JOIN cases c ON c.batch=r.batch
                          WHERE r.id=? ORDER BY c.id""", (run,))
    matches = []
    for row in rows:
        text = normalize(row["question"])
        if phrase == text:
            rank = 0
        elif exact.search(text):
            rank = 1 if distinctive else 2
        elif len(terms) > 1 and all(term.search(text) for term in terms):
            rank = 2
        elif pairs and sum(a + b in text for a, b in pairs) >= max(2, (2 * len(pairs) + 2) // 3):
            rank = 3
        else:
            continue
        matches.append((rank, row["id"], row["question"]))
    return sorted(matches)


def lookup_case(con, run, *, question=None, keywords=None, candidate=None, include_result=None):
    if candidate is not None:
        origin, number, intent = candidate.split(":")
        if origin != run:
            raise MissingRecord("当前评测轮次已切换，请在当前轮次重新找题。")
        question = int(number)
        if include_result is None:
            include_result = intent == "result"
    if include_result is None:
        include_result = question is not None
    if question is not None:
        return read_case_result(con, run, question, include_result=include_result)

    matches = search_candidates(con, run, keywords)
    if not matches:
        return {"status": "no_match", "message": "本轮没有找到匹配的题目，请补充基金名、完整基金代码或原题短语。"}
    if len(matches) == 1 and matches[0][0] <= 1:
        return read_case_result(con, run, matches[0][1], include_result=include_result)

    intent = "result" if include_result else "find"
    candidates = [{"choice": i, "id": q, "question": text, "candidate": f"{run}:{q}:{intent}"}
                  for i, (_, q, text) in enumerate(matches[:8], 1)]
    return {"status": "confirm_case", "total": len(matches), "candidates": candidates,
            "message": "请按返回顺序列出候选序号、原题号和题目，等用户确认。若候选未列全，可请用户补充关键词。"}
