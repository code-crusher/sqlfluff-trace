"""Implementation of Rule ST01."""

from typing import Optional

from sqlfluff.core.parser import BaseSegment, NewlineSegment, WhitespaceSegment
from sqlfluff.core.rules import BaseRule, LintFix, LintResult, RuleContext
from sqlfluff.core.rules.crawlers import SegmentSeekerCrawler
from sqlfluff.utils.functional import FunctionalContext, sp


class Rule_ST01(BaseRule):
    """Do not specify ``else null`` in a case when statement (redundant).

    **Anti-pattern**

    .. code-block:: sql

        select
            case
                when name like '%cat%' then 'meow'
                when name like '%dog%' then 'woof'
                else null
            end
        from x

    **Best practice**

    Omit ``else null``

    .. code-block:: sql

        select
            case
                when name like '%cat%' then 'meow'
                when name like '%dog%' then 'woof'
            end
        from x

    .. note::
        If the redundant ``else null`` clause contains comments, those comments
        are preserved. They are re-homed onto their own line immediately after
        the last ``WHEN`` clause (the same place a comment in that position
        would be written), rather than being deleted along with the clause.
    """

    name = "structure.else_null"
    aliases = ("L035",)
    groups: tuple[str, ...] = ("all", "structure")
    crawl_behaviour = SegmentSeekerCrawler({"case_expression"})
    is_fix_compatible = True

    def _eval(self, context: RuleContext) -> Optional[LintResult]:
        """Find rule violations and provide fixes.

        0. Look for a case expression
        1. Look for "ELSE"
        2. Mark "ELSE" for deletion (populate "fixes")
        3. Backtrack and mark all newlines/whitespaces for deletion
        4. Look for a raw "NULL" segment
        5.a. The raw "NULL" segment is found, we mark it for deletion and return
        5.b. We reach the end of case when without matching "NULL": the rule passes

        If the redundant ``ELSE NULL`` clause contains any comments they would
        otherwise be deleted along with the clause, so they are first re-homed
        onto their own line immediately after the last ``WHEN`` clause.
        """
        assert context.segment.is_type("case_expression")
        children = FunctionalContext(context).segment.children()
        else_clause = children.first(sp.is_type("else_clause"))

        # Does the "ELSE" have a "NULL"? NOTE: Here, it's safe to look for
        # "NULL", as an expression would *contain* NULL but not be == NULL.
        if else_clause and else_clause.children(
            lambda child: child.raw_upper == "NULL"
        ):
            # Found ELSE with NULL. Delete the whole else clause as well as
            # indents/whitespaces/meta preceding the ELSE. :TRICKY: Note
            # the use of reversed() to make select() effectively search in
            # reverse.
            before_else = children.reversed().select(
                start_seg=else_clause[0],
                loop_while=sp.or_(sp.is_type("whitespace", "newline"), sp.is_meta()),
            )
            fixes = []
            # The else clause is about to be deleted wholesale, which would
            # silently take any comments inside it with it. Instead re-home
            # them onto their own line immediately after the last "WHEN"
            # clause (or after the "CASE" keyword if there is no "WHEN").
            # NOTE: A multi-line block comment is lexed as one comment
            # segment per line, so consecutive comment lines of one comment
            # must be moved as a single verbatim group (with the newlines and
            # indentation between them). Inline comments are self-contained
            # on one line.
            else_children = else_clause[0].segments
            groups: list[list[BaseSegment]] = []
            current: list[BaseSegment] = []
            in_block_comment = False
            for seg in else_children:
                if seg.is_type("comment"):
                    current.append(seg)
                    if seg.is_type("block_comment"):
                        # An unterminated block comment segment means we're
                        # in the body of a multi-line comment; a terminated
                        # one ends it.
                        in_block_comment = not seg.raw.rstrip().endswith("*/")
                    else:
                        in_block_comment = False
                elif seg.is_type("newline", "whitespace") and in_block_comment:
                    # Keep the newlines/indentation between the lines of a
                    # multi-line comment so it is moved across verbatim.
                    current.append(seg)
                elif current:
                    groups.append(current)
                    current = []
                    in_block_comment = False
            if current:
                groups.append(current)
            comments = [seg for group in groups for seg in group]
            if comments:
                before_else_segments = list(before_else)
                is_multiline = any(
                    seg.is_type("newline") for seg in before_else_segments
                )
                # The indentation of the line the "else" sat on, used to
                # re-home comments at the same level.
                indent = next(
                    (
                        seg.raw
                        for seg in before_else_segments
                        if seg.is_type("whitespace")
                    ),
                    "",
                )
                # Index of the "else" clause within the case expression, so
                # we can tell what follows it (e.g. a newline which already
                # terminates a trailing inline comment).
                next_seg_index = children.index(else_clause[0]) + 1
                next_seg = (
                    children[next_seg_index] if next_seg_index < len(children) else None
                )

                def is_inline(comment: BaseSegment) -> bool:
                    """Whether the comment terminates the rest of the line."""
                    return comment.is_type("inline_comment")

                def line_break() -> list[BaseSegment]:
                    # Break the line and re-indent to the same level the
                    # "else" keyword was on, so re-homed comments sit at
                    # the same level as the "when" clauses.
                    if is_multiline:
                        return [NewlineSegment(), WhitespaceSegment(indent)]
                    return [NewlineSegment()]

                moved: list[BaseSegment] = []
                prev_group_inline = False
                for i, group in enumerate(groups):
                    if i == 0:
                        if is_multiline:
                            prefix: list[BaseSegment] = line_break()
                        else:
                            prefix = [WhitespaceSegment(" ")]
                    elif is_multiline or prev_group_inline:
                        # Start a new line if laying out multi-line or the
                        # previous comment was an inline comment, which
                        # comments out the rest of the line.
                        prefix = line_break()
                    else:
                        prefix = [WhitespaceSegment(" ")]
                    moved.extend(prefix)
                    moved.extend(group)
                    prev_group_inline = is_inline(group[-1])
                # If the last re-homed comment is an inline comment it
                # comments out the rest of the line, so make sure whatever
                # followed the "else" clause still starts on a new line.
                # The indent is supplied by that following segment's own
                # leading whitespace.
                if prev_group_inline and (
                    next_seg is None or not next_seg.is_type("newline")
                ):
                    moved.append(NewlineSegment())
                anchor = children.last(sp.is_type("when_clause")).get()
                if anchor is None:
                    anchor = children.first(sp.is_keyword("case")).get()
                assert anchor is not None
                fixes.append(LintFix.create_after(anchor, moved, source=comments))
            fixes.append(LintFix.delete(else_clause[0]))
            fixes.extend(LintFix.delete(seg) for seg in before_else)
            return LintResult(
                anchor=context.segment,
                fixes=fixes,
            )
        return None
