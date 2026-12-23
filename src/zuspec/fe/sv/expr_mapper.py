"""Expression mapping from SystemVerilog to Zuspec IR."""
from typing import Optional
import pyslang


from zuspec.ir.core.expr import (
    Expr,
    ExprBin,
    ExprCompare,
    ExprCast,
    ExprIn,
    ExprRange,
    ExprRangeList,
    ExprUnary,
    ExprConstant,
    ExprCall,
    ExprAttribute,
    ExprSubscript,
    ExprRefLocal,
    ExprRefField,
    TypeExprRefSelf,
    ExprAwait,
    BinOp,
    UnaryOp,
    CmpOp,
    BoolOp,
    ExprBool,
    ExprIfExp,
    ExprConcat,
    ExprReplicate,
    ExprPartSelect,
    ExprRefParam,
    ExprStructField,
    ExprStructLiteral,
)
from zuspec.ir.core.data_type import DataTypeInt
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.config import SVToZuspecConfig

_LOGICAL = {'BinaryOperator.LogicalAnd': BoolOp.And,
            'BinaryOperator.LogicalOr': BoolOp.Or}


class ExprMapper:
    """Maps SystemVerilog expressions to Zuspec IR.
    
    Handles:
    - Binary operations (+, -, *, &, |, etc.)
    - Unary operations (!, ~, -, +)
    - Comparisons (==, !=, <, >, <=, >=)
    - Constants (integers, strings)
    - References (variables, parameters)
    - Member access (obj.field)
    - Array subscript (arr[i])
    - Function calls
    
    Rejects 4-state operators (===, !==)
    """
    
    def __init__(self, config: SVToZuspecConfig, error_reporter: ErrorReporter):
        self.config = config
        self.error_reporter = error_reporter
        self._field_context: dict = {}  # field name → index in DataTypeComponent.fields
        #: Maps a slang type to an IR type, for casts (set by the class mapper).
        self.type_fn = None
        #: Called with each unpacked-array parameter an expression names
        #: (a package's ``localparam`` table), which maps to ``ExprRefParam``.
        self.on_param = None
        #: A :class:`~zuspec.fe.sv.source_loc.SourceLoc`; when set, each IR
        #: node and error gets the position of its source. None: no positions.
        self.locs = None

    def set_field_context(self, field_map: dict) -> None:
        """Set the field name→index map used to resolve ClassProperty references."""
        self._field_context = field_map
    
    def map_expression(self, sv_expr) -> Optional[Expr]:
        """Map a SystemVerilog expression to Zuspec IR.
        
        Args:
            sv_expr: The slang expression object
            
        Returns:
            Zuspec IR Expr or None on error
        """
        if self.locs is None:
            return self._map_expression(sv_expr)
        return self.locs.mapped(sv_expr, self._map_expression, self.error_reporter)

    def _map_expression(self, sv_expr) -> Optional[Expr]:
        if sv_expr is None:
            return None
        
        try:
            # Get expression kind
            expr_kind = sv_expr.kind if hasattr(sv_expr, 'kind') else None
            
            if expr_kind is None:
                self.error_reporter.error(f"Unknown expression type: {type(sv_expr)}")
                return None
            
            if expr_kind == pyslang.ast.ExpressionKind.BinaryOp:
                return self._map_binary_op(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.UnaryOp:
                return self._map_unary_op(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.IntegerLiteral:
                return self._map_integer_literal(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.UnbasedUnsizedIntegerLiteral:
                return self._map_unbased_literal(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.StringLiteral:
                return self._map_string_literal(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.NamedValue:
                return self._map_named_value(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.MemberAccess:
                return self._map_member_access(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.ElementSelect:
                return self._map_element_select(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.Call:
                return self._map_call(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.Conversion:
                return self._map_conversion(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.ConditionalOp:
                return self._map_conditional(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.Inside:
                return self._map_inside(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.Concatenation:
                return self._map_concatenation(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.Replication:
                return self._map_replication(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.RangeSelect:
                return self._map_range_select(sv_expr)
            elif expr_kind == pyslang.ast.ExpressionKind.StructuredAssignmentPattern:
                return self._map_struct_pattern(sv_expr)
            else:
                self.error_reporter.error(f"Unsupported expression kind: {expr_kind}")
                return None
                
        except Exception as e:
            self.error_reporter.error(f"Error mapping expression: {str(e)}")
            return None
    
    def _map_binary_op(self, sv_expr) -> Optional[ExprBin]:
        """Map binary operation."""
        try:
            # Get operator
            if not hasattr(sv_expr, 'op'):
                self.error_reporter.error("Binary operation missing operator")
                return None
            
            op_str = str(sv_expr.op)
            
            # Wildcard equality (``==?``/``!=?``) has no IR op. Case
            # equality (``===``/``!==``) maps to ``CmpOp.CaseEq``/``CaseNotEq``.
            if sv_expr.op in (pyslang.ast.BinaryOperator.WildcardEquality,
                              pyslang.ast.BinaryOperator.WildcardInequality):
                self.error_reporter.error(
                    f"4-state operator not supported: {op_str}",
                    suggestion="Use ==, !=, === or !=="
                )
                return None
            
            if op_str in _LOGICAL:
                left = self.map_expression(sv_expr.left)
                right = self.map_expression(sv_expr.right)
                if left is None or right is None:
                    return None
                return ExprBool(op=_LOGICAL[op_str], values=[left, right])

            # Map operator to Zuspec
            zuspec_op = self._map_binary_operator(op_str)
            if zuspec_op is None:
                return None
            
            # Map operands
            left = self.map_expression(sv_expr.left)
            right = self.map_expression(sv_expr.right)
            
            if left is None or right is None:
                return None

            if isinstance(zuspec_op, CmpOp):
                return ExprCompare(left=left, ops=[zuspec_op], comparators=[right])
            return ExprBin(lhs=left, op=zuspec_op, rhs=right)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping binary op: {str(e)}")
            return None
    
    def _map_inside(self, sv_expr) -> Optional[ExprIn]:
        """``x inside {2, [4:8]}``"""
        value = self.map_expression(sv_expr.left)
        ranges = []
        for r in sv_expr.rangeList:
            if r.kind == pyslang.ast.ExpressionKind.ValueRange:
                lo, hi = self.map_expression(r.left), self.map_expression(r.right)
                if lo is None or hi is None:
                    return None
                ranges.append(ExprRange(lower=lo, upper=hi))
            else:
                v = self.map_expression(r)
                if v is None:
                    return None
                ranges.append(ExprRange(lower=v))
        if value is None:
            return None
        return ExprIn(value=value, container=ExprRangeList(ranges=ranges))

    def _map_conditional(self, sv_expr) -> Optional[ExprIfExp]:
        """Map ``c ? a : b`` (one plain condition, no ``matches``)."""
        conds = list(sv_expr.conditions)
        if len(conds) != 1 or conds[0].pattern is not None:
            self.error_reporter.error("Unsupported conditional: pattern or multiple conditions")
            return None
        test = self.map_expression(conds[0].expr)
        body = self.map_expression(sv_expr.left)
        orelse = self.map_expression(sv_expr.right)
        if test is None or body is None or orelse is None:
            return None
        return ExprIfExp(test=test, body=body, orelse=orelse)

    def _map_binary_operator(self, op_str: str):
        """Map SystemVerilog binary operator to Zuspec."""
        op_map = {
            'BinaryOperator.Add': BinOp.Add,
            'BinaryOperator.Subtract': BinOp.Sub,
            'BinaryOperator.Multiply': BinOp.Mult,
            'BinaryOperator.Divide': BinOp.Div,
            'BinaryOperator.Mod': BinOp.Mod,
            'BinaryOperator.BinaryAnd': BinOp.BitAnd,
            'BinaryOperator.BinaryOr': BinOp.BitOr,
            'BinaryOperator.BinaryXor': BinOp.BitXor,
            'BinaryOperator.LogicalShiftLeft': BinOp.LShift,
            'BinaryOperator.LogicalShiftRight': BinOp.RShift,
            # Comparisons: an ExprCompare
            'BinaryOperator.Equality': CmpOp.Eq,
            'BinaryOperator.Inequality': CmpOp.NotEq,
            'BinaryOperator.CaseEquality': CmpOp.CaseEq,
            'BinaryOperator.CaseInequality': CmpOp.CaseNotEq,
            'BinaryOperator.LessThan': CmpOp.Lt,
            'BinaryOperator.LessThanEqual': CmpOp.LtE,
            'BinaryOperator.GreaterThan': CmpOp.Gt,
            'BinaryOperator.GreaterThanEqual': CmpOp.GtE,
        }
        
        if op_str not in op_map:
            self.error_reporter.error(f"Unsupported binary operator: {op_str}")
            return None
        
        return op_map[op_str]
    
    def _map_unary_op(self, sv_expr) -> Optional[ExprUnary]:
        """Map unary operation."""
        try:
            op_str = str(sv_expr.op) if hasattr(sv_expr, 'op') else None
            if not op_str:
                self.error_reporter.error("Unary operation missing operator")
                return None
            
            # Map operator
            zuspec_op = self._map_unary_operator(op_str)
            if zuspec_op is None:
                return None
            
            # Map operand
            operand = self.map_expression(sv_expr.operand)
            if operand is None:
                return None
            
            if isinstance(zuspec_op, tuple):         # an inverted reduction
                return ExprUnary(op=UnaryOp.Not,
                                 operand=ExprUnary(op=zuspec_op[1], operand=operand))
            return ExprUnary(op=zuspec_op, operand=operand)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping unary op: {str(e)}")
            return None
    
    def _map_unary_operator(self, op_str: str):
        """Map SystemVerilog unary operator to Zuspec."""
        op_map = {
            'UnaryOperator.BitwiseNot': UnaryOp.Invert,
            'UnaryOperator.LogicalNot': UnaryOp.Not,
            'UnaryOperator.Plus': UnaryOp.UAdd,
            'UnaryOperator.Minus': UnaryOp.USub,
            'UnaryOperator.BitwiseAnd': UnaryOp.AndReduce,
            'UnaryOperator.BitwiseOr': UnaryOp.OrReduce,
            'UnaryOperator.BitwiseXor': UnaryOp.XorReduce,
        }
        # ~&x, ~|x, ~^x (and ^~x): the reduction, inverted.
        inv = {
            'UnaryOperator.BitwiseNand': UnaryOp.AndReduce,
            'UnaryOperator.BitwiseNor': UnaryOp.OrReduce,
            'UnaryOperator.BitwiseXnor': UnaryOp.XorReduce,
        }
        if op_str in inv:
            return ('inv', inv[op_str])
        
        if op_str not in op_map:
            self.error_reporter.error(f"Unsupported unary operator: {op_str}")
            return None
        
        return op_map[op_str]
    
    def _map_unbased_literal(self, sv_expr) -> Optional[ExprConstant]:
        """``'0`` / ``'1``: every bit of the context's width zero or one.
        ``'x`` / ``'z`` are not synthesizable values here."""
        w = sv_expr.type.bitWidth
        v = str(sv_expr.literalValue)
        if v not in ("0", "1"):
            self.error_reporter.error(f"Unsupported unbased literal '{v}")
            return None
        return ExprConstant(value=((1 << w) - 1) if v == "1" else 0, width=w, signed=False)

    def _map_integer_literal(self, sv_expr) -> Optional[ExprConstant]:
        """Map integer literal."""
        try:
            # A sized literal (``1'b0``) keeps its width: a concatenation
            # needs it. Its sign is in ``signed``; None only for an unsized
            # signed one (``16``).
            if sv_expr.value.hasUnknown:
                self.error_reporter.error(f"a literal with x or z bits: '{sv_expr.syntax}'")
                return None
            signed = bool(sv_expr.type.isSigned)
            if sv_expr.isUnsizedInteger:
                return ExprConstant(value=int(sv_expr.value), width=0,
                                    signed=None if signed else False)
            return ExprConstant(value=int(sv_expr.value), width=sv_expr.type.bitWidth,
                                signed=signed)
        except Exception as e:
            self.error_reporter.error(f"Error mapping integer literal: {str(e)}")
            return None
    
    def _map_string_literal(self, sv_expr) -> Optional[ExprConstant]:
        """Map string literal."""
        try:
            value = str(sv_expr)
            return ExprConstant(value=value)
        except Exception as e:
            self.error_reporter.error(f"Error mapping string literal: {str(e)}")
            return None
    
    def _map_named_value(self, sv_expr) -> Optional[Expr]:
        """Map named value reference — field ref or local."""
        try:
            if not hasattr(sv_expr, 'symbol'):
                self.error_reporter.error("Named value has no symbol")
                return None
            sym = sv_expr.symbol
            name = sym.name
            # If this is a class property that's in our field context, emit a field ref
            if (sym.kind == pyslang.ast.SymbolKind.ClassProperty
                    and name in self._field_context):
                idx = self._field_context[name]
                return ExprRefField(base=TypeExprRefSelf(), index=idx)
            if sym.kind == pyslang.ast.SymbolKind.Parameter:
                # A scalar parameter is its value; a table (an unpacked
                # array) is a reference to it, by name.
                if getattr(sym.type, 'isUnpackedArray', False):
                    if self.on_param is not None:
                        self.on_param(sym)
                    return ExprRefParam(name=name)
                if getattr(sym.type, 'isIntegral', False):
                    return ExprConstant(value=int(sym.value.value),
                                        width=sym.type.bitWidth,
                                        signed=bool(sym.type.isSigned))
            return ExprRefLocal(name=name)
        except Exception as e:
            self.error_reporter.error(f"Error mapping named value: {str(e)}")
            return None
    
    def _map_struct_pattern(self, sv_expr) -> Optional[ExprStructLiteral]:
        """``'{a: x, b: y}`` (and ``default: v``) as a struct literal; the
        struct type is the expression's (from its context)."""
        if list(getattr(sv_expr, 'typeSetters', [])) or list(getattr(sv_expr, 'indexSetters', [])):
            self.error_reporter.error(f"'{sv_expr.syntax}': only member and default "
                                      f"keys in a struct literal")
            return None
        fields = []
        for ms in sv_expr.memberSetters:
            v = self.map_expression(ms.expr)
            if v is None:
                return None
            fields.append(ExprStructField(name=ms.member.name, value=v))
        dflt = None
        ds = getattr(sv_expr, 'defaultSetter', None)
        if ds is not None:
            dflt = self.map_expression(ds)
            if dflt is None:
                return None
        return ExprStructLiteral(fields=fields, default=dflt)

    def _map_concatenation(self, sv_expr) -> Optional[ExprConcat]:
        """``{a, b, ...}``, the first operand most significant."""
        values = [self.map_expression(o) for o in sv_expr.operands]
        if any(v is None for v in values):
            return None
        return ExprConcat(values=values)

    def _map_replication(self, sv_expr) -> Optional[ExprReplicate]:
        """``{n{v}}`` with a constant count."""
        n = sv_expr.count.constant
        value = self.map_expression(sv_expr.concat)
        if n is None or value is None:
            self.error_reporter.error(f"replication: '{sv_expr.syntax}'")
            return None
        return ExprReplicate(count=int(n.value), value=value)

    def _plain_bits(self, sv_expr) -> bool:
        """A select counts bits from 0 in the IR, which does not hold a
        packed array's bounds: a select of ``bit [15:8]``, ``bit [0:7]`` or
        ``bit [3:0][7:0]`` is an error, not other bits."""
        t = sv_expr.value.type.canonicalType
        if type(t).__name__ != "PackedArrayType":
            return True
        if t.range.right == 0 and t.range.left >= 0 and t.elementType.bitWidth == 1:
            return True
        self.error_reporter.error(f"'{sv_expr.syntax}': a select of a packed array that is "
                                  f"not one dimension of bits [n:0]: '{sv_expr.value.type}'")
        return False

    def _map_range_select(self, sv_expr) -> Optional[ExprPartSelect]:
        """``x[h:l]`` (constant bounds), ``x[b +: w]`` and ``x[b -: w]``
        (constant width), as ``ExprPartSelect`` from the lowest bit."""
        K = pyslang.ast.RangeSelectionKind
        if not self._plain_bits(sv_expr):
            return None
        value = self.map_expression(sv_expr.value)
        if value is None:
            return None
        kind = sv_expr.selectionKind
        if kind == K.Simple:
            h, l = sv_expr.left.constant, sv_expr.right.constant
            if h is None or l is None:
                self.error_reporter.error(f"part select with variable bounds: '{sv_expr.syntax}'")
                return None
            h, l = int(h.value), int(l.value)
            return ExprPartSelect(value=value, base=ExprConstant(value=min(h, l)),
                                  width=abs(h - l) + 1)
        w = sv_expr.right.constant
        if w is None:
            self.error_reporter.error(f"part select with a variable width: '{sv_expr.syntax}'")
            return None
        w = int(w.value)
        base = self.map_expression(sv_expr.left)
        if base is None:
            return None
        if kind == K.IndexedDown and w != 1:
            if isinstance(base, ExprConstant):
                base = ExprConstant(value=base.value - (w - 1))
            else:
                base = ExprBin(lhs=base, op=BinOp.Sub, rhs=ExprConstant(value=w - 1))
        return ExprPartSelect(value=value, base=base, width=w)

    def _map_member_access(self, sv_expr) -> Optional[ExprAttribute]:
        """Map member access (obj.field)."""
        try:
            # Get base object
            value = self.map_expression(sv_expr.value)
            if value is None:
                return None
            
            # Get member name
            if hasattr(sv_expr, 'member'):
                attr = str(sv_expr.member.name)
            else:
                self.error_reporter.error("Member access has no member name")
                return None
            
            return ExprAttribute(value=value, attr=attr)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping member access: {str(e)}")
            return None
    
    def _map_element_select(self, sv_expr) -> Optional[ExprSubscript]:
        """Map element select (array subscript)."""
        try:
            if not self._plain_bits(sv_expr):
                return None
            # Get base array
            value = self.map_expression(sv_expr.value)
            if value is None:
                return None
            
            # Get selector (index)
            selector = self.map_expression(sv_expr.selector)
            if selector is None:
                return None
            
            return ExprSubscript(value=value, slice=selector)
            
        except Exception as e:
            self.error_reporter.error(f"Error mapping element select: {str(e)}")
            return None
    
    def _map_call(self, sv_expr) -> Optional[Expr]:
        """Map function/method call."""
        try:
            # Method call on a field: count.write(...) / count.read()
            tc = getattr(sv_expr, 'thisClass', None)
            if tc is not None and tc.kind == pyslang.ast.ExpressionKind.NamedValue:
                sym = tc.symbol
                if (sym.kind == pyslang.ast.SymbolKind.ClassProperty
                        and sym.name in self._field_context):
                    idx = self._field_context[sym.name]
                    receiver = ExprRefField(base=TypeExprRefSelf(), index=idx)
                    method_name = sv_expr.subroutine.name
                    is_task = sv_expr.subroutine.subroutineKind == pyslang.ast.SubroutineKind.Task
                    args = [self.map_expression(a) for a in sv_expr.arguments]
                    args = [a for a in args if a is not None]
                    call = ExprCall(
                        func=ExprAttribute(value=receiver, attr=method_name),
                        args=args,
                        keywords=[],
                    )
                    return ExprAwait(value=call) if is_task else call

            # Generic call
            func_name = sv_expr.subroutine.name if hasattr(sv_expr, 'subroutine') else "unknown"
            func_ref = ExprRefLocal(name=func_name)
            args = []
            if hasattr(sv_expr, 'arguments'):
                for arg in sv_expr.arguments:
                    arg_expr = self.map_expression(arg)
                    if arg_expr:
                        args.append(arg_expr)
            return ExprCall(func=func_ref, args=args, keywords=[])

        except Exception as e:
            self.error_reporter.error(f"Error mapping call: {str(e)}")
            return None
    
    def _map_conversion(self, sv_expr) -> Optional[Expr]:
        """A cast written in the source (``int'(x)``, ``t'(x)``) is an
        ``ExprCast`` to its type (when ``type_fn`` is set); an implicit
        conversion is just its operand."""
        try:
            operand = self.map_expression(sv_expr.operand)
            syn = getattr(sv_expr, "syntax", None)
            # A cast right inside parentheses, so also the inner one of
            # ``16'(8'(x))``, has the parentheses as its syntax.
            while (syn is not None and syn.kind.name == "ParenthesizedExpression"
                    and sv_expr.conversionKind == pyslang.ast.ConversionKind.Explicit):
                syn = syn.expression
            if (operand is not None and self.type_fn is not None and syn is not None
                    and syn.kind.name == "SignedCastExpression"):
                # ``signed'(x)``: the same bits. (``const'(x)`` has this
                # kind too, and x's sign.) Kept when x has that sign already:
                # what is around the cast does not widen what is in it.
                t = sv_expr.type
                if (bool(t.isSigned) == bool(sv_expr.operand.type.isSigned)
                        and sv_expr.operand.kind.name == "NamedValue"):
                    return operand
                return ExprCast(target_type=DataTypeInt(
                    bits=int(t.bitWidth), signed=bool(t.isSigned),
                    four_state=bool(t.isFourState)), value=operand)
            if (operand is not None and self.type_fn is not None and syn is not None
                    and syn.kind.name == "CastExpression"):
                t = self.type_fn(sv_expr.type)
                if t is not None:
                    return ExprCast(target_type=t, value=operand)
            return operand
        except Exception as e:
            self.error_reporter.error(f"Error mapping conversion: {str(e)}")
            return None
