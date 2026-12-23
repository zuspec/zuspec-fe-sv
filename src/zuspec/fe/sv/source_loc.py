"""Source positions of the IR nodes and errors a mapper makes."""
from typing import Optional

from zuspec.ir.core.base import Loc
from zuspec.ir.core.expr import Expr
from zuspec.ir.core.stmt import Stmt


class SourceLoc:
    """Positions from the source manager of a slang compilation.

    A position in a macro's expansion is that of the macro's use."""

    def __init__(self, source_manager):
        self._sm = source_manager

    def at(self, location) -> Optional[Loc]:
        """The file, line and column (from 1) of a slang ``SourceLocation``;
        None for a node with no source."""
        if location is None:
            return None
        location = self._sm.getFullyExpandedLoc(location)
        if not self._sm.isFileLoc(location):
            return None
        line = self._sm.getLineNumber(location)
        if line < 1:
            return None
        return Loc(file=str(self._sm.getFileName(location)), line=line,
                   pos=self._sm.getColumnNumber(location))

    def of(self, node) -> Optional[Loc]:
        """Where a slang statement or expression starts."""
        rng = getattr(node, "sourceRange", None)
        return self.at(rng.start) if rng is not None else None

    def mapped(self, node, map_fn, reporter):
        """``map_fn(node)``, with the position of *node* on the IR nodes it
        returns and on the errors it reports to *reporter*, except those that
        have one already (from a node inside *node*)."""
        n = len(reporter.errors)
        ret = map_fn(node)
        if ret is None and len(reporter.errors) == n:
            return ret
        loc = self.of(node)
        if loc is not None:
            self.fill(ret, loc)
            self.fill_errors(reporter.errors[n:], loc)
        return ret

    @staticmethod
    def fill_errors(errors, loc: Optional[Loc]) -> None:
        for e in errors:
            if loc is not None and e.line is None:
                e.file_path, e.line, e.column = loc.file, loc.line, loc.pos

    @classmethod
    def fill(cls, x, loc: Optional[Loc]) -> None:
        """Gives *loc* to the statements and expressions at and under *x* that
        have none. Stops at a node that has one: what is under it was filled
        when it was mapped. Types are left alone: they are shared."""
        if isinstance(x, (list, tuple)):
            for y in x:
                cls.fill(y, loc)
        elif isinstance(x, (Expr, Stmt)) and x.loc is None:
            x.loc = loc
            for f in x.__dataclass_fields__:
                cls.fill(getattr(x, f), loc)
