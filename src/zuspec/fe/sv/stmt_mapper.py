"""Statement mapping from SystemVerilog to Zuspec IR."""
from typing import Optional, List
import pyslang


from zuspec.ir.core.stmt import (
    Stmt,
    StmtAssign,
    StmtIf,
    StmtFor,
    StmtWhile,
    StmtReturn,
    StmtBreak,
    StmtContinue,
    StmtExpr,
    StmtAnnAssign,
    StmtAugAssign,
)
from zuspec.ir.core.expr import (AugOp, BinOp, ExprBin, ExprCall, ExprRefLocal, ExprConstant,
                                 ExprRefUnresolved)
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.expr_mapper import ExprMapper


_BO = pyslang.ast.BinaryOperator
_UO = pyslang.ast.UnaryOperator

# ``t op= v``: the compound assignments with an IR operator.
_AUG = {_BO.Add: AugOp.Add, _BO.Subtract: AugOp.Sub, _BO.Multiply: AugOp.Mult,
        _BO.Divide: AugOp.Div, _BO.Mod: AugOp.Mod, _BO.BinaryAnd: AugOp.BitAnd,
        _BO.BinaryOr: AugOp.BitOr, _BO.BinaryXor: AugOp.BitXor,
        _BO.LogicalShiftLeft: AugOp.LShift, _BO.ArithmeticShiftLeft: AugOp.LShift,
        _BO.LogicalShiftRight: AugOp.RShift}

# ``t++``/``++t``/``t--``/``--t`` as statements: ``t += 1``/``t -= 1``.
_INCDEC = {_UO.Postincrement: AugOp.Add, _UO.Preincrement: AugOp.Add,
           _UO.Postdecrement: AugOp.Sub, _UO.Predecrement: AugOp.Sub}


def is_incdec(sv_expr) -> bool:
    """True if *sv_expr* is ``t++``, ``++t``, ``t--`` or ``--t``."""
    return getattr(sv_expr, "kind", None) == pyslang.ast.ExpressionKind.UnaryOp \
        and sv_expr.op in _INCDEC


class StmtMapper:
    """Maps SystemVerilog statements to Zuspec IR.
    
    Handles:
    - Assignments (blocking and non-blocking)
    - Conditionals (if/else)
    - Loops (for, while, foreach)
    - Return statements
    - Break/continue
    - Expression statements
    """
    
    def __init__(
        self,
        config: SVToZuspecConfig,
        error_reporter: ErrorReporter,
        expr_mapper: ExprMapper,
    ):
        self.config = config
        self.error_reporter = error_reporter
        self.expr_mapper = expr_mapper
        #: Maps a local's slang type to an IR type (set by the class mapper).
        self.type_fn = None
    
    #: Whether the statements being mapped run once only, so that a static
    #: local's initial value is an assignment where it is declared.
    static_init = False

    def map_statement(self, sv_stmt) -> Optional[Stmt]:
        """Map a SystemVerilog statement to Zuspec IR.

        The statement's attributes (``(* fw_ii = 1 *) forever ...``) become
        the result's ``annotations``.

        Args:
            sv_stmt: The slang statement object

        Returns:
            Zuspec IR Stmt or None on error
        """
        locs = self.expr_mapper.locs
        if locs is None:
            ret = self._map_statement(sv_stmt)
        else:
            ret = locs.mapped(sv_stmt, self._map_statement, self.error_reporter)
        if ret is not None and not isinstance(ret, list):
            from zuspec.fe.sv.function_mapper import syntax_attributes
            anns = syntax_attributes(getattr(sv_stmt, "syntax", None))
            if anns:
                ret.annotations = list(ret.annotations) + anns
        return ret

    def _map_statement(self, sv_stmt) -> Optional[Stmt]:
        if sv_stmt is None:
            return None
        
        try:
            # Get statement kind
            stmt_kind = sv_stmt.kind if hasattr(sv_stmt, 'kind') else None
            
            if stmt_kind is None:
                self.error_reporter.error(f"Unknown statement type: {type(sv_stmt)}")
                return None
            
            # Assignment / expression statement
            if stmt_kind == pyslang.ast.StatementKind.ExpressionStatement:
                return self._map_expression_statement(sv_stmt)
            
            # Return statement
            elif stmt_kind == pyslang.ast.StatementKind.Return:
                return self._map_return(sv_stmt)
            
            # Conditional statement
            elif stmt_kind == pyslang.ast.StatementKind.Conditional:
                return self._map_conditional(sv_stmt)
            
            # For loop
            elif stmt_kind == pyslang.ast.StatementKind.ForLoop:
                return self._map_for_loop(sv_stmt)
            
            # While loop
            elif stmt_kind == pyslang.ast.StatementKind.WhileLoop:
                return self._map_while_loop(sv_stmt)

            # The IR's loops test before the body
            elif stmt_kind == pyslang.ast.StatementKind.DoWhileLoop:
                self.error_reporter.error("'do .. while' is not supported: write the body "
                                          "once before a 'while' loop")
                return None

            # Forever loop
            elif stmt_kind == pyslang.ast.StatementKind.ForeverLoop:
                return self._map_forever_loop(sv_stmt)
            
            # Break statement
            elif stmt_kind == pyslang.ast.StatementKind.Break:
                return StmtBreak()
            
            # Continue statement
            elif stmt_kind == pyslang.ast.StatementKind.Continue:
                return StmtContinue()
            
            # Block (list of statements)
            elif stmt_kind == pyslang.ast.StatementKind.Block:
                return self._map_block(sv_stmt)
            
            # Statement list
            elif stmt_kind == pyslang.ast.StatementKind.List:
                return self._map_statement_list(sv_stmt)

            # Local variable declaration
            elif stmt_kind == pyslang.ast.StatementKind.VariableDeclaration:
                sym = sv_stmt.symbol
                if sym.initializer is not None and not self.static_init \
                        and sym.lifetime == pyslang.ast.VariableLifetime.Static:
                    self.error_reporter.error(
                        f"local '{sym.name}' is static with an initial value, which it gets "
                        f"once only: make it automatic")
                    return None
                return self._map_var_decl(sv_stmt)

            else:
                self.error_reporter.error(f"Unsupported statement kind: {stmt_kind}")
                return None
                
        except Exception as e:
            self.error_reporter.error(f"Error mapping statement: {str(e)}")
            return None
    
    def map_statements(self, sv_stmts) -> List[Stmt]:
        """Map a list of SystemVerilog statements.
        
        Args:
            sv_stmts: List or iterator of slang statement objects
            
        Returns:
            List of Zuspec IR Stmt objects
        """
        stmts = []
        
        try:
            if sv_stmts is None:
                return stmts
            
            # Handle different types of statement containers
            if hasattr(sv_stmts, '__iter__'):
                for sv_stmt in sv_stmts:
                    mapped = self.map_statement(sv_stmt)
                    if mapped:
                        # If it's a list, extend; otherwise append
                        if isinstance(mapped, list):
                            stmts.extend(mapped)
                        else:
                            stmts.append(mapped)
            else:
                # Single statement
                mapped = self.map_statement(sv_stmts)
                if mapped:
                    if isinstance(mapped, list):
                        stmts.extend(mapped)
                    else:
                        stmts.append(mapped)
        
        except Exception as e:
            self.error_reporter.error(f"Error mapping statements: {str(e)}")
        
        return stmts
    
    def _map_expression_statement(self, sv_stmt) -> Optional[Stmt]:
        """Map expression statement (including assignments)."""
        try:
            # Get the expression
            if not hasattr(sv_stmt, 'expr'):
                return None
            
            sv_expr = sv_stmt.expr
            expr_kind = sv_expr.kind if hasattr(sv_expr, 'kind') else None
            
            # Check if it's an assignment
            if expr_kind == pyslang.ast.ExpressionKind.Assignment:
                return self._map_assignment(sv_expr)

            # t++, ++t, t--, --t: a write of t (StmtAugAssign)
            if is_incdec(sv_expr):
                return self._map_incdec(sv_expr)
            
            # Otherwise, it's just an expression statement
            expr = self.expr_mapper.map_expression(sv_expr)
            if expr:
                return StmtExpr(expr=expr)
            
            return None
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping expression statement: {str(e)}")
            return None
    
    def _map_assignment(self, sv_expr) -> Optional[StmtAssign]:
        """Map assignment expression."""
        try:
            # Get left side (target)
            if not hasattr(sv_expr, 'left'):
                self.error_reporter.error("Assignment missing left side")
                return None

            # t op= v: slang's right side is ``<lvalue ref> op v``
            if getattr(sv_expr, 'isCompound', False):
                return self._map_compound(sv_expr)
            
            target_expr = self.expr_mapper.map_expression(sv_expr.left)
            if not target_expr:
                return None
            
            # Get right side (value)
            if not hasattr(sv_expr, 'right'):
                self.error_reporter.error("Assignment missing right side")
                return None
            
            value_expr = self.expr_mapper.map_expression(sv_expr.right)
            if not value_expr:
                return None
            
            # Create assignment
            return StmtAssign(targets=[target_expr], value=value_expr)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping assignment: {str(e)}")
            return None
    
    def _map_compound(self, sv_expr) -> Optional[StmtAugAssign]:
        """``t op= v`` as ``StmtAugAssign(t, op, v)``."""
        op = _AUG.get(sv_expr.op)
        if op is None:
            self.error_reporter.error(
                f"Unsupported compound assignment: {str(sv_expr.syntax).strip()}")
            return None
        rhs = sv_expr.right
        if getattr(rhs, 'kind', None) != pyslang.ast.ExpressionKind.BinaryOp:
            self.error_reporter.error(
                f"Unexpected compound assignment form: {str(sv_expr.syntax).strip()}")
            return None
        target = self.expr_mapper.map_expression(sv_expr.left)
        value = self.expr_mapper.map_expression(rhs.right)
        if target is None or value is None:
            return None
        return StmtAugAssign(target=target, op=op, value=value)

    def _map_incdec(self, sv_expr) -> Optional[StmtAugAssign]:
        """``t++``/``++t`` as ``t += 1``, ``t--``/``--t`` as ``t -= 1``
        (as a statement, pre and post are the same)."""
        target = self.expr_mapper.map_expression(sv_expr.operand)
        if target is None:
            return None
        return StmtAugAssign(target=target, op=_INCDEC[sv_expr.op],
                             value=ExprConstant(value=1))

    def _map_var_decl(self, sv_stmt) -> Optional[StmtAnnAssign]:
        """``T x = init;``: a typed local (``ir_type``), its initializer
        as the value."""
        sym = sv_stmt.symbol
        ir_type = self.type_fn(sym.type) if self.type_fn is not None else None
        if ir_type is None:
            self.error_reporter.error(f"Unsupported type of local {sym.name}: {sym.type}")
            return None
        value = None
        if sym.initializer is not None:
            value = self.expr_mapper.map_expression(sym.initializer)
            if value is None:
                return None
        return StmtAnnAssign(target=ExprRefLocal(name=sym.name),
                             # the type is ``ir_type``; the annotation only
                             # names it (a typedef), so equal types compare equal
                             annotation=ExprRefUnresolved(
                                 name=getattr(ir_type, "ref_name", None) or ""),
                             value=value, ir_type=ir_type)

    def _map_return(self, sv_stmt) -> Optional[StmtReturn]:
        """Map return statement."""
        try:
            # Get return value expression
            value_expr = None
            if hasattr(sv_stmt, 'expr') and sv_stmt.expr:
                value_expr = self.expr_mapper.map_expression(sv_stmt.expr)
            
            return StmtReturn(value=value_expr)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping return: {str(e)}")
            return None
    
    def _map_conditional(self, sv_stmt) -> Optional[StmtIf]:
        """Map if/else statement."""
        try:
            # Get condition
            if not hasattr(sv_stmt, 'conditions') or not sv_stmt.conditions:
                self.error_reporter.error("Conditional missing condition")
                return None
            
            # Get first condition (TODO: handle multiple conditions for else-if)
            conditions = list(sv_stmt.conditions)
            if not conditions:
                return None
            
            first_cond = conditions[0]
            
            # Map test expression
            test_expr = self.expr_mapper.map_expression(first_cond.expr)
            if not test_expr:
                return None
            
            # Map then body
            body = []
            then_stmt = getattr(sv_stmt, 'ifTrue', None) or getattr(first_cond, 'stmt', None)
            if then_stmt:
                body = self.map_statements(then_stmt)
            
            # Map else body
            orelse = []
            else_stmt = getattr(sv_stmt, 'ifFalse', None) or getattr(sv_stmt, 'elseClause', None)
            if else_stmt:
                orelse = self.map_statements(else_stmt)
            
            return StmtIf(test=test_expr, body=body, orelse=orelse)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping conditional: {str(e)}")
            return None
    
    def _map_for_loop(self, sv_stmt) -> Optional[StmtFor]:
        """``for (v = a; v op b; step)`` with one loop variable, as
        ``for v in range(a, stop, k)`` (``StmtFor`` over a call of
        ``range``): ``v < b`` stops at ``b``, ``v <= b`` at ``b + 1``,
        ``v > b`` at ``b`` and ``v >= b`` at ``b - 1``; the step is
        ``v++``/``v--`` or ``v += k``/``v -= k`` with a constant ``k``,
        counting up for ``<``/``<=`` and down for ``>``/``>=``. A loop
        variable declared in the header is declared before the loop (slang
        puts its declaration there). Any other form is an error."""
        try:
            def bad(why):
                self.error_reporter.error(f"for loop: {why}: '{sv_stmt.syntax}'")
                return None

            loop_vars = list(getattr(sv_stmt, 'loopVars', None) or [])
            inits = list(getattr(sv_stmt, 'initializers', None) or [])
            if len(loop_vars) + len(inits) != 1:
                return bad("one loop variable")
            if loop_vars:
                sym, start = loop_vars[0], loop_vars[0].initializer
            else:
                i = inits[0]
                if i.kind != pyslang.ast.ExpressionKind.Assignment \
                        or getattr(i, 'isCompound', False) \
                        or i.left.kind != pyslang.ast.ExpressionKind.NamedValue:
                    return bad("the initializer is not 'v = a'")
                sym, start = i.left.symbol, i.right
            if start is None:
                return bad("no initial value")

            def is_var(e):
                return e is not None and e.kind == pyslang.ast.ExpressionKind.NamedValue \
                    and e.symbol == sym

            cond = sv_stmt.stopExpr
            down = {_BO.LessThan: False, _BO.LessThanEqual: False,
                    _BO.GreaterThan: True, _BO.GreaterThanEqual: True}
            if cond is None or cond.kind != pyslang.ast.ExpressionKind.BinaryOp \
                    or cond.op not in down or not is_var(cond.left):
                return bad("the condition is not 'v < b', 'v <= b', 'v > b' or 'v >= b'")
            steps = list(sv_stmt.steps)
            if len(steps) != 1:
                return bad("one step")
            st = steps[0]
            if is_incdec(st) and is_var(st.operand):
                k = 1 if _INCDEC[st.op] == AugOp.Add else -1
            elif st.kind == pyslang.ast.ExpressionKind.Assignment \
                    and getattr(st, 'isCompound', False) and is_var(st.left) \
                    and st.right.kind == pyslang.ast.ExpressionKind.BinaryOp \
                    and st.right.op in (_BO.Add, _BO.Subtract) \
                    and isinstance(self.expr_mapper.map_expression(st.right.right),
                                   ExprConstant):
                k = self.expr_mapper.map_expression(st.right.right).value
                if st.right.op == _BO.Subtract:
                    k = -k
            else:
                return bad("the step is not 'v++', 'v--', 'v += k' or 'v -= k'")
            if k == 0 or (k < 0) != down[cond.op]:
                return bad("the step does not move towards the bound")

            first = self.expr_mapper.map_expression(start)
            stop = self.expr_mapper.map_expression(cond.right)
            if first is None or stop is None:
                return None
            if cond.op == _BO.LessThanEqual:
                stop = ExprBin(lhs=stop, op=BinOp.Add, rhs=ExprConstant(value=1))
            elif cond.op == _BO.GreaterThanEqual:
                stop = ExprBin(lhs=stop, op=BinOp.Sub, rhs=ExprConstant(value=1))
            body = self.map_statements(sv_stmt.body) if sv_stmt.body is not None else []
            return StmtFor(target=ExprRefLocal(name=sym.name),
                           iter=ExprCall(func=ExprRefUnresolved(name="range"),
                                         args=[first, stop, ExprConstant(value=k)]),
                           body=body, orelse=[])

        except Exception as e:
            self.error_reporter.error(f"Error mapping for loop: {str(e)}")
            return None
    
    def _map_while_loop(self, sv_stmt) -> Optional[StmtWhile]:
        """Map while loop."""
        try:
            # Get condition
            if not hasattr(sv_stmt, 'cond'):
                self.error_reporter.error("While loop missing condition")
                return None
            
            test_expr = self.expr_mapper.map_expression(sv_stmt.cond)
            if not test_expr:
                return None
            
            # Map body
            body = []
            if hasattr(sv_stmt, 'body') and sv_stmt.body:
                body = self.map_statements(sv_stmt.body)
            
            return StmtWhile(test=test_expr, body=body, orelse=[])
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping while loop: {str(e)}")
            return None
    
    def _map_forever_loop(self, sv_stmt) -> Optional[StmtWhile]:
        """Map forever loop → StmtWhile(test=True, ...)."""
        try:
            body = []
            if hasattr(sv_stmt, 'body') and sv_stmt.body:
                body = self.map_statements(sv_stmt.body)
            return StmtWhile(test=ExprConstant(value=True), body=body, orelse=[])
        except Exception as e:
            self.error_reporter.error(f"Error mapping forever loop: {str(e)}")
            return None

    def _map_block(self, sv_stmt) -> List[Stmt]:
        """Map block statement (begin/end)."""
        try:
            body = []
            if hasattr(sv_stmt, 'body') and sv_stmt.body:
                body = self.map_statements(sv_stmt.body)
            return body
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping block: {str(e)}")
            return []
    
    def _map_statement_list(self, sv_stmt) -> List[Stmt]:
        """Map statement list."""
        try:
            stmts = []
            if hasattr(sv_stmt, 'list'):
                for s in sv_stmt.list:
                    mapped = self.map_statement(s)
                    if mapped:
                        if isinstance(mapped, list):
                            stmts.extend(mapped)
                        else:
                            stmts.append(mapped)
            return stmts
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping statement list: {str(e)}")
            return []
