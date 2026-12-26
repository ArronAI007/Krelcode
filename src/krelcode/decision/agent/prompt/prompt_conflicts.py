"""Deterministic prompt conflict analysis.

The shapes it consumes (``PromptFragment`` → ``PromptConflict``) and the
tokenizing helpers live in ``prompt_conflict_models``; this module owns the
analysis itself, including its memoization.
"""

from __future__ import annotations

import itertools
from collections import OrderedDict
import hashlib
from typing import Optional, Sequence, Tuple

from .fragments import PromptFragment
from .prompt_conflict_models import (
    PROMPT_CONFLICT_VERSION,
    PromptConflict,
    PromptConflictReport,
    SEVERITY_ERROR,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    STATUS_AMBIGUOUS,
    STATUS_RESOLVED,
)
from .prompt_conflict_models import _CONDITIONAL_RE, _Directive, _MAX_SENTENCES, _MAX_SOURCE_CHARS, _OPPOSITE_GROUPS, _authority_key, _contains_value, _hash, _instruction_fragment, _opposing_values, _polarity, _sentences, _similar, _subject_tokens


class PromptConflictAnalyzer:
    """Detect clear directive contradictions without a model call."""

    # 每步装配都会调用一次 analyze；同一个 turn 里各步的 fragment 集合几乎相同
    # （系统提示词、规则、playbook 都不变），而分析本身是纯函数。缓存键覆盖
    # fragment 身份 + 内容摘要 + 参数，命中后直接复用报告。
    CACHE_SIZE = 8
    DIRECTIVE_CACHE_SIZE = 512
    TOTAL_HITS = 0
    TOTAL_MISSES = 0

    def __init__(
        self,
        *,
        min_similarity: float = 0.72,
        max_conflicts: int = 100,
        max_directives: int = 2000,
        max_comparisons: int = 100_000,
    ) -> None:
        self.min_similarity = max(0.4, min(float(min_similarity), 1.0))
        self.max_conflicts = max(1, min(int(max_conflicts), 500))
        self.max_directives = max(1, min(int(max_directives), 5000))
        self.max_comparisons = max(
            1, min(int(max_comparisons), 500_000))
        self._cache: OrderedDict[
            Tuple[object, ...],
            Tuple[Tuple[PromptConflict, ...], bool],
        ] = OrderedDict()
        self._directive_cache: OrderedDict[
            Tuple[object, ...], Tuple[Tuple[_Directive, ...], bool]] = OrderedDict()
        self.cache_hits = 0
        self.cache_misses = 0

    def cache_key(self, directives: Sequence[_Directive]) -> Tuple[object, ...]:
        """Identity of the *analyzed* input: the ordered directive set.

        Keying on fragments would miss on every step (the conversation grows),
        while the conflict computation only depends on directives — and
        conversation fragments rarely produce any, because
        ``_instruction_fragment`` restricts analysis to instruction layers.
        """
        digest = hashlib.sha256()
        for directive in directives:
            fragment = directive.fragment
            digest.update("|".join((
                str(fragment.id),
                str(fragment.layer),
                str(fragment.source),
                str(fragment.scope),
                repr(_authority_key(fragment)),
                directive.sentence,
                str(directive.polarity),
                str(directive.conditional),
            )).encode("utf-8"))
        return (
            len(directives),
            digest.hexdigest(),
            self.min_similarity,
            self.max_conflicts,
            self.max_directives,
            self.max_comparisons,
        )

    def analyze(self, fragments: Sequence[PromptFragment]) -> PromptConflictReport:
        """Analyze fragment conflicts, memoized by input identity.

        The analyzer runs on every step of every turn while the fragment set is
        mostly static, so an identical input must not be re-split into
        directives and re-compared (~880 directives / ~4000 pairs for the
        built-in prompt alone). Reports are frozen values, so sharing one
        instance between callers is safe.
        """
        fragments = tuple(fragments)
        directives, analyzed_fragments, scanned_truncated = self._directives(
            fragments)
        key = self.cache_key(directives)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.cache_hits += 1
            type(self).TOTAL_HITS += 1
            conflicts, core_truncated = cached
        else:
            self.cache_misses += 1
            type(self).TOTAL_MISSES += 1
            conflicts, core_truncated = self._conflicts(directives)
            if self.CACHE_SIZE > 0:        # 允许显式关闭（测量/调试）
                self._cache[key] = (conflicts, core_truncated)
                while len(self._cache) > self.CACHE_SIZE:
                    self._cache.popitem(last=False)
        return PromptConflictReport(
            conflicts=conflicts,
            fragment_count=len(fragments),
            analyzed_fragment_count=analyzed_fragments,
            directive_count=len(directives),
            truncated=scanned_truncated or core_truncated,
        )

    def _directives(
        self,
        fragments: Tuple[PromptFragment, ...],
    ) -> tuple[list[_Directive], int, bool]:
        directives: list[_Directive] = []
        analyzed_fragments = 0
        truncated = False
        for fragment in fragments:
            if not _instruction_fragment(fragment):
                continue
            analyzed_fragments += 1
            if len(fragment.content) > _MAX_SOURCE_CHARS:
                truncated = True
            fragment_directives, fragment_truncated = self._fragment_directives(
                fragment)
            truncated = truncated or fragment_truncated
            for directive in fragment_directives:
                if len(directives) >= self.max_directives:
                    truncated = True
                    break
                directives.append(directive)
            if len(directives) >= self.max_directives:
                break
        return directives, analyzed_fragments, truncated

    def _conflicts(
        self,
        directives: Sequence[_Directive],
    ) -> tuple[Tuple[PromptConflict, ...], bool]:
        candidate_pairs, comparisons_truncated = self._candidate_pairs(directives)
        truncated = comparisons_truncated
        conflicts: list[PromptConflict] = []
        seen: set[tuple[str, str, str, str]] = set()
        for left_index, right_index in candidate_pairs:
            candidate = self._compare(
                directives[left_index], directives[right_index])
            if candidate is None:
                continue
            key = (
                candidate.left_fragment_id,
                candidate.right_fragment_id,
                candidate.code,
                candidate.topic_hash,
            )
            if key in seen:
                continue
            seen.add(key)
            conflicts.append(candidate)

        conflicts.sort(key=lambda item: (
            item.severity != SEVERITY_ERROR,
            -item.confidence,
            item.left_fragment_id,
            item.right_fragment_id,
            item.id,
        ))
        if len(conflicts) > self.max_conflicts:
            conflicts = conflicts[:self.max_conflicts]
            truncated = True
        return tuple(conflicts), truncated

    def _fragment_directives(
        self,
        fragment: PromptFragment,
    ) -> tuple[tuple[_Directive, ...], bool]:
        """Split one fragment into directives, memoized by content.

        The same fragment (AGENTS.md, rules, playbooks) reappears on every step;
        re-splitting it into sentences and tokens is pure work.
        """
        key = (
            fragment.id,
            fragment.layer,
            fragment.source,
            hashlib.sha256(
                str(fragment.content).encode("utf-8")).hexdigest(),
        )
        cached = self._directive_cache.get(key)
        if cached is not None:
            self._directive_cache.move_to_end(key)
            return cached
        sentences = _sentences(fragment.content)
        truncated = len(sentences) >= _MAX_SENTENCES
        built: list[_Directive] = []
        for sentence in sentences:
            subject = _subject_tokens(sentence)
            polarity = _polarity(sentence)
            if not subject or (polarity == 0 and len(subject) < 2):
                continue
            built.append(_Directive(
                fragment=fragment,
                sentence=sentence,
                subject=subject,
                polarity=polarity,
                conditional=bool(_CONDITIONAL_RE.search(sentence)),
            ))
        result = (tuple(built), truncated)
        self._directive_cache[key] = result
        while len(self._directive_cache) > self.DIRECTIVE_CACHE_SIZE:
            self._directive_cache.popitem(last=False)
        return result

    def _candidate_pairs(
        self,
        directives: Sequence[_Directive],
    ) -> tuple[tuple[tuple[int, int], ...], bool]:
        """Index direct negations by shared topics and explicit value contrasts."""
        buckets: dict[str, list[int]] = {}
        for index, directive in enumerate(directives):
            for token in directive.subject:
                buckets.setdefault(f"token:{token}", []).append(index)

        pairs: set[tuple[int, int]] = set()
        truncated = False
        # Rare/specific buckets go first so a common word cannot consume the
        # comparison budget before a more relevant signal is examined.
        ordered = sorted(buckets.items(), key=lambda item: (len(item[1]), item[0]))
        for _, members in ordered:
            if len(members) < 2:
                continue
            negative = [
                index for index in members
                if directives[index].polarity < 0
            ]
            affirmative = [
                index for index in members
                if directives[index].polarity >= 0
            ]
            for first, second in itertools.product(negative, affirmative):
                pair = (first, second) if first < second else (second, first)
                if pair in pairs:
                    continue
                if len(pairs) >= self.max_comparisons:
                    truncated = True
                    break
                pairs.add(pair)
            if truncated:
                break

        if not truncated:
            for left_values, right_values in _OPPOSITE_GROUPS:
                left_side: list[int] = []
                right_side: list[int] = []
                for index, directive in enumerate(directives):
                    subject = frozenset(directive.subject)
                    left_match = _contains_value(subject, left_values)
                    right_match = _contains_value(subject, right_values)
                    if left_match == right_match:
                        continue
                    (left_side if left_match else right_side).append(index)
                for first, second in itertools.product(left_side, right_side):
                    pair = (first, second) if first < second else (second, first)
                    if pair in pairs:
                        continue
                    if len(pairs) >= self.max_comparisons:
                        truncated = True
                        break
                    pairs.add(pair)
                if truncated:
                    break
        return tuple(sorted(pairs)), truncated

    def _compare(
        self, left: _Directive, right: _Directive,
    ) -> Optional[PromptConflict]:
        if left.fragment.id == right.fragment.id and left.sentence == right.sentence:
            return None
        similarity = _similar(left.subject, right.subject)
        code = ""
        confidence = 0
        if (
            left.polarity
            and right.polarity
            and left.polarity != right.polarity
            and similarity >= self.min_similarity
        ):
            code = "direct_negation"
            confidence = int(96 if similarity >= 0.99 else 78)
        elif _opposing_values(left.subject, right.subject):
            # Opposing values intentionally tolerate low whole-sentence overlap
            # (for example "use tabs for indentation" vs "use spaces for
            # indentation"); residual context equality was checked by the
            # opposition detector.
            code = "opposing_value"
            confidence = 90 if similarity >= 0.99 else 76
        if not code:
            return None

        if left.conditional != right.conditional:
            return None
        if left.conditional or right.conditional:
            code = f"conditional_{code}"
            confidence = max(50, confidence - 14)

        left_key = _authority_key(left.fragment)
        right_key = _authority_key(right.fragment)
        if left_key < right_key:
            winner = left.fragment.id
            status = STATUS_RESOLVED
            resolution = self._resolution(left.fragment, right.fragment, left_key, right_key)
        elif right_key < left_key:
            winner = right.fragment.id
            status = STATUS_RESOLVED
            resolution = self._resolution(right.fragment, left.fragment, right_key, left_key)
        else:
            winner = ""
            status = STATUS_AMBIGUOUS
            resolution = "equal_authority"

        severity = (
            SEVERITY_INFO
            if left.conditional or right.conditional
            else SEVERITY_WARNING
            if status == STATUS_RESOLVED
            else SEVERITY_ERROR
        )
        left_first = (left.fragment.id, left.sentence) <= (
            right.fragment.id, right.sentence)
        if not left_first:
            left, right = right, left
        topic = tuple(sorted(set(left.subject) | set(right.subject)))
        topic_hash = _hash(topic)
        conflict_id = _hash({
            "version": PROMPT_CONFLICT_VERSION,
            "code": code,
            "left": left.fragment.id,
            "right": right.fragment.id,
            "topic": topic_hash,
            "left_directive": left.digest,
            "right_directive": right.digest,
        })[:20]
        return PromptConflict(
            id=conflict_id,
            code=code,
            severity=severity,
            status=status,
            resolution=resolution,
            confidence=min(100, confidence),
            left_fragment_id=left.fragment.id,
            right_fragment_id=right.fragment.id,
            left_source=left.fragment.source,
            right_source=right.fragment.source,
            left_layer=left.fragment.layer,
            right_layer=right.fragment.layer,
            left_scope=left.fragment.scope,
            right_scope=right.fragment.scope,
            winner_fragment_id=winner,
            topic_hash=topic_hash,
            left_directive_hash=left.digest,
            right_directive_hash=right.digest,
            left_token_count=len(left.subject),
            right_token_count=len(right.subject),
            token_overlap=len(set(left.subject) & set(right.subject)),
        )

    @staticmethod
    def _resolution(
        winner: PromptFragment,
        loser: PromptFragment,
        winner_key: tuple[int, int, int, str],
        loser_key: tuple[int, int, int, str],
    ) -> str:
        if winner_key[0] == 0:
            return "managed_policy"
        if winner_key[2] != loser_key[2]:
            return "layer_precedence"
        if winner_key[1] != loser_key[1]:
            return "rule_precedence"
        return "authority_precedence"


__all__ = [
    "PROMPT_CONFLICT_VERSION",
    "PromptConflict",
    "PromptConflictAnalyzer",
    "PromptConflictReport",
    "SEVERITY_ERROR",
    "SEVERITY_INFO",
    "SEVERITY_WARNING",
    "STATUS_AMBIGUOUS",
    "STATUS_RESOLVED",
]
