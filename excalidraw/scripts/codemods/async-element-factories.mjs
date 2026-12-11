import path from "node:path";
import { fileURLToPath } from "node:url";
import { Node, Project, SyntaxKind } from "ts-morph";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../..");

const SEED_FUNCTIONS = [
  {
    file: "packages/element/src/idAllocator.ts",
    names: ["allocateElementId"],
  },
  {
    file: "packages/element/src/newElement.ts",
    names: [
      "newElement",
      "newEmbeddableElement",
      "newIframeElement",
      "newFrameElement",
      "newMagicFrameElement",
      "newTextElement",
      "newFreeDrawElement",
      "newLinearElement",
      "newArrowElement",
      "newImageElement",
    ],
  },
  {
    file: "packages/element/src/duplicate.ts",
    names: ["duplicateElement", "duplicateElements"],
  },
  {
    file: "packages/element/src/transform.ts",
    names: ["convertToExcalidrawElements"],
  },
];

const FORBIDDEN_CALLEE_NAMES = new Set([
  "describe",
  "fdescribe",
  "xdescribe",
  "useEffect",
  "useLayoutEffect",
  "useMemo",
  "useCallback",
  "setState",
  "setAppState",
  "flushSync",
  "throttleRAF",
  "debounce",
  "requestAnimationFrame",
  "setTimeout",
  "setInterval",
  "act",
]);

const FORBIDDEN_ARRAY_METHODS = new Set([
  "map",
  "flatMap",
  "forEach",
  "reduce",
  "reduceRight",
  "filter",
  "some",
  "every",
  "find",
  "findIndex",
  "sort",
]);

const FORBIDDEN_CLASS_METHODS = new Set([
  "render",
  "componentDidMount",
  "componentDidUpdate",
  "componentWillUnmount",
  "shouldComponentUpdate",
  "getSnapshotBeforeUpdate",
]);

const FORBIDDEN_ACTION_PROPS = new Set([
  "predicate",
  "keyTest",
  "label",
  "icon",
  "checked",
]);

function isFunctionLike(node) {
  return (
    Node.isFunctionDeclaration(node) ||
    Node.isFunctionExpression(node) ||
    Node.isArrowFunction(node) ||
    Node.isMethodDeclaration(node) ||
    Node.isConstructorDeclaration(node) ||
    Node.isGetAccessorDeclaration(node) ||
    Node.isSetAccessorDeclaration(node)
  );
}

function getEnclosingFunction(node) {
  let cur = node.getParent();
  while (cur) {
    if (isFunctionLike(cur)) {
      return cur;
    }
    cur = cur.getParent();
  }
  return undefined;
}

function getCanonicalDeclaration(fn) {
  if (Node.isFunctionDeclaration(fn) || Node.isMethodDeclaration(fn)) {
    return fn;
  }
  if (Node.isArrowFunction(fn) || Node.isFunctionExpression(fn)) {
    const parent = fn.getParent();
    if (
      parent &&
      (Node.isVariableDeclaration(parent) ||
        Node.isPropertyDeclaration(parent) ||
        Node.isPropertyAssignment(parent))
    ) {
      return parent;
    }
    // Handle `foo = withBatchedUpdates((...) => ...)`
    if (parent && Node.isCallExpression(parent)) {
      const grandParent = parent.getParent();
      if (
        grandParent &&
        (Node.isVariableDeclaration(grandParent) ||
          Node.isPropertyDeclaration(grandParent) ||
          Node.isPropertyAssignment(grandParent))
      ) {
        return grandParent;
      }
    }
  }
  return undefined;
}

function isJsxNode(node) {
  return (
    Node.isJsxElement(node) ||
    Node.isJsxSelfClosingElement(node) ||
    Node.isJsxFragment(node)
  );
}

function returnsJsxDirectly(fn) {
  if (Node.isArrowFunction(fn)) {
    const body = fn.getBody();
    if (!Node.isBlock(body)) {
      let expr = body;
      while (Node.isParenthesizedExpression(expr)) {
        expr = expr.getExpression();
      }
      if (isJsxNode(expr)) {
        return true;
      }
    }
  }
  const returns = fn.getDescendantsOfKind(SyntaxKind.ReturnStatement);
  for (const ret of returns) {
    if (getEnclosingFunction(ret) !== fn) {
      continue;
    }
    let expr = ret.getExpression();
    while (expr && Node.isParenthesizedExpression(expr)) {
      expr = expr.getExpression();
    }
    if (expr && isJsxNode(expr)) {
      return true;
    }
  }
  return false;
}

function getCalleeName(callExpr) {
  const expr = callExpr.getExpression();
  if (Node.isIdentifier(expr)) {
    return { obj: null, prop: expr.getText() };
  }
  if (Node.isPropertyAccessExpression(expr)) {
    return {
      obj: expr.getExpression().getText(),
      prop: expr.getName(),
    };
  }
  return { obj: null, prop: null };
}

function isInsidePromiseAll(callExpr) {
  let cur = callExpr.getParent();
  while (cur && Node.isParenthesizedExpression(cur)) {
    cur = cur.getParent();
  }
  if (cur && Node.isCallExpression(cur)) {
    const { obj, prop } = getCalleeName(cur);
    if (obj === "Promise" && (prop === "all" || prop === "allSettled")) {
      return true;
    }
  }
  return false;
}

function checkCanMakeAsync(fn) {
  if (!fn) {
    return { ok: false, reason: "top-level module scope (no enclosing function)" };
  }
  if (Node.isConstructorDeclaration(fn)) {
    return { ok: false, reason: "constructor cannot be async" };
  }
  if (Node.isGetAccessorDeclaration(fn) || Node.isSetAccessorDeclaration(fn)) {
    return { ok: false, reason: "getter/setter cannot be async" };
  }
  if (Node.isMethodDeclaration(fn)) {
    const name = fn.getName();
    if (FORBIDDEN_CLASS_METHODS.has(name)) {
      return { ok: false, reason: `React lifecycle method '${name}'` };
    }
  }
  if (returnsJsxDirectly(fn)) {
    return { ok: false, reason: "React component returning JSX" };
  }

  const parent = fn.getParent();
  if (parent && Node.isPropertyAssignment(parent)) {
    const propName = parent.getName();
    if (FORBIDDEN_ACTION_PROPS.has(propName)) {
      return { ok: false, reason: `synchronous action property '${propName}'` };
    }
  }

  if (parent && Node.isCallExpression(parent)) {
    const { obj, prop } = getCalleeName(parent);
    if (prop && FORBIDDEN_CALLEE_NAMES.has(prop)) {
      return { ok: false, reason: `callback passed to '${prop}()'` };
    }
    if (
      obj &&
      (obj === "describe" || obj === "fdescribe" || obj === "xdescribe")
    ) {
      return { ok: false, reason: `callback passed to '${obj}.${prop}()'` };
    }
    if (obj === "Array" && prop === "from") {
      return { ok: false, reason: "callback passed to 'Array.from()'" };
    }
    if (prop && FORBIDDEN_ARRAY_METHODS.has(prop)) {
      if (prop === "map" && isInsidePromiseAll(parent)) {
        return { ok: true };
      }
      return { ok: false, reason: `callback passed to '.${prop}()'` };
    }
  }

  return { ok: true };
}

function unwrapParens(node) {
  let cur = node;
  while (cur.getParent() && Node.isParenthesizedExpression(cur.getParent())) {
    cur = cur.getParent();
  }
  return cur;
}

function isInsideTryBlock(node, stopAtFn) {
  let cur = node.getParent();
  while (cur && cur !== stopAtFn) {
    if (Node.isTryStatement(cur)) {
      return true;
    }
    cur = cur.getParent();
  }
  return false;
}

function needsParensForAwait(callExpr) {
  const parent = callExpr.getParent();
  if (!parent) {
    return false;
  }
  if (Node.isParenthesizedExpression(parent)) {
    return false;
  }
  if (
    Node.isPropertyAccessExpression(parent) &&
    parent.getExpression() === callExpr
  ) {
    return true;
  }
  if (
    Node.isElementAccessExpression(parent) &&
    parent.getExpression() === callExpr
  ) {
    return true;
  }
  if (Node.isCallExpression(parent) && parent.getExpression() === callExpr) {
    return true;
  }
  if (Node.isNewExpression(parent) && parent.getExpression() === callExpr) {
    return true;
  }
  if (
    Node.isNonNullExpression(parent) ||
    Node.isAsExpression(parent) ||
    Node.isSatisfiesExpression(parent) ||
    Node.isPostfixUnaryExpression(parent)
  ) {
    return true;
  }
  if (
    Node.isBinaryExpression(parent) &&
    parent.getOperatorToken().getKind() === SyntaxKind.AsteriskAsteriskToken
  ) {
    return true;
  }
  return false;
}

function wrapReturnTypeInPromise(fn) {
  const rtNode = fn.getReturnTypeNode();
  if (!rtNode) {
    return;
  }
  if (rtNode.getKind() === SyntaxKind.TypePredicate) {
    return;
  }
  const text = rtNode.getText().trim();
  if (text.startsWith("Promise<") || /\bPromise</.test(text)) {
    return;
  }
  rtNode.replaceWithText(`Promise<${text}>`);
}

function resolveCallTargetDecls(callExpr, typeChecker) {
  const expr = callExpr.getExpression();
  let sym = typeChecker.getSymbolAtLocation(expr);
  if (!sym && Node.isPropertyAccessExpression(expr)) {
    sym = typeChecker.getSymbolAtLocation(expr.getNameNode());
  }
  if (!sym) {
    return [];
  }
  const visited = new Set();
  while (sym && sym.isAlias() && !visited.has(sym)) {
    visited.add(sym);
    const aliased = sym.getAliasedSymbol();
    if (!aliased) {
      break;
    }
    sym = aliased;
  }
  return sym ? sym.getDeclarations() : [];
}

function main() {
  const dryRun = process.argv.includes("--dry-run");
  const extraSeeds = [];
  for (let i = 2; i < process.argv.length; i++) {
    if (process.argv[i] === "--seed" && process.argv[i + 1]) {
      const [file, name] = process.argv[++i].split(":");
      extraSeeds.push({ file, names: [name] });
    }
  }
  const project = new Project({
    tsConfigFilePath: path.join(repoRoot, "tsconfig.json"),
  });

  const typeChecker = project.getTypeChecker();
  const asyncDecls = new Set();

  // Seed initial async factory declarations
  for (const seed of [...SEED_FUNCTIONS, ...extraSeeds]) {
    const absPath = path.join(repoRoot, seed.file);
    const sf = project.getSourceFile(absPath);
    if (!sf) {
      throw new Error(`Seed source file not found in tsconfig project: ${seed.file}`);
    }
    for (const name of seed.names) {
      let target;
      if (name.includes(".")) {
        const [className, memberName] = name.split(".");
        const cls = sf.getClass(className);
        if (!cls) {
          throw new Error(`Seed class '${className}' not found in ${seed.file}`);
        }
        target = cls.getMethod(memberName) || cls.getProperty(memberName);
      } else {
        target =
          sf.getVariableDeclaration(name) ||
          sf.getFunction(name) ||
          sf
            .getDescendantsOfKind(SyntaxKind.VariableDeclaration)
            .find((d) => d.getName() === name);
      }
      if (!target) {
        throw new Error(`Seed declaration '${name}' not found in ${seed.file}`);
      }
      asyncDecls.add(target);
    }
  }

  console.log(`Seeded ${asyncDecls.size} async declarations.`);

  const skippedSites = new Map();
  const modifiedFiles = new Set();
  let totalAwaitsInserted = 0;
  let totalFunctionsMadeAsync = 0;

  const MAX_PASSES = 20;
  for (let pass = 1; pass <= MAX_PASSES; pass++) {
    let passChanges = 0;
    skippedSites.clear();

    for (const sf of project.getSourceFiles()) {
      const relPath = path.relative(repoRoot, sf.getFilePath());
      if (relPath.startsWith("node_modules") || relPath.endsWith(".d.ts")) {
        continue;
      }

      const calls = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      // Sort bottom-up (innermost / latest first) so nested replacements never collide
      calls.sort((a, b) => b.getStart() - a.getStart());

      for (const call of calls) {
        if (call.wasForgotten()) {
          continue;
        }
        const decls = resolveCallTargetDecls(call, typeChecker);
        const matchesAsync =
          decls.some((d) => asyncDecls.has(d)) ||
          (call.getExpression().getText() === "Keyboard.withModifierKeys" &&
            call.getArguments().length >= 2 &&
            isFunctionLike(call.getArguments()[1]) &&
            call.getArguments()[1].isAsync());
        if (!matchesAsync) {
          continue;
        }

        const outer = unwrapParens(call);
        const outerParent = outer.getParent();

        // Already awaited
        if (outerParent && Node.isAwaitExpression(outerParent)) {
          continue;
        }

        const enclosingFn = getEnclosingFunction(call);
        const isDirectReturn =
          (outerParent && Node.isReturnStatement(outerParent)) ||
          (enclosingFn &&
            Node.isArrowFunction(enclosingFn) &&
            enclosingFn.getBody() === outer);

        // Already inside an async function and directly returned (outside try)
        if (
          isDirectReturn &&
          enclosingFn &&
          enclosingFn.isAsync() &&
          !isInsideTryBlock(call, enclosingFn)
        ) {
          continue;
        }

        const canMake = checkCanMakeAsync(enclosingFn);
        if (!canMake.ok) {
          const line = call.getStartLineNumber();
          const key = `${relPath}:${line}`;
          if (!skippedSites.has(key)) {
            skippedSites.set(key, {
              file: relPath,
              line,
              callText: call.getExpression().getText(),
              reason: canMake.reason,
            });
          }
          continue;
        }

        // Make enclosing function async if not already, and only propagate
        // to callers when transitioning a previously synchronous function.
        if (!enclosingFn.isAsync()) {
          enclosingFn.setIsAsync(true);
          wrapReturnTypeInPromise(enclosingFn);
          totalFunctionsMadeAsync++;
          passChanges++;
          modifiedFiles.add(relPath);

          const canon = getCanonicalDeclaration(enclosingFn);
          if (canon && !asyncDecls.has(canon)) {
            asyncDecls.add(canon);
            passChanges++;
          }
        }

        // If it's a direct return (not in a try block), we don't need redundant `await`
        if (isDirectReturn && !isInsideTryBlock(call, enclosingFn)) {
          continue;
        }

        const originalText = call.getText();
        const wrapped = needsParensForAwait(call)
          ? `(await ${originalText})`
          : `await ${originalText}`;
        call.replaceWithText(wrapped);
        totalAwaitsInserted++;
        passChanges++;
        modifiedFiles.add(relPath);
      }
    }

    console.log(`Pass ${pass}: ${passChanges} changes`);
    if (passChanges === 0) {
      break;
    }
  }

  console.log(`\nSummary:`);
  console.log(`  Modified files: ${modifiedFiles.size}`);
  console.log(`  Functions made async: ${totalFunctionsMadeAsync}`);
  console.log(`  Awaits inserted: ${totalAwaitsInserted}`);
  console.log(`  Skipped awkward synchronous sites: ${skippedSites.size}`);

  if (skippedSites.size > 0) {
    console.log(`\nSkipped sites requiring manual architectural cleanup:`);
    const sorted = [...skippedSites.values()].sort((a, b) =>
      a.file === b.file ? a.line - b.line : a.file.localeCompare(b.file),
    );
    for (const s of sorted) {
      console.log(`  ${s.file}:${s.line}  [${s.callText}]  (${s.reason})`);
    }
  }

  if (!dryRun) {
    project.saveSync();
    console.log(`\nSaved changes to disk.`);
  } else {
    console.log(`\nDry run complete (no files written).`);
  }
}

main();
