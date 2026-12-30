// Finds the timers and animation loops that can keep a phone awake: every `setInterval`,
// every animation frame that requests itself again, and polls that opt in to running while
// hidden. It reads the source with the TypeScript compiler, so code inside string templates
// (the pages spaces run in their own frames) and `setTimeout` chains are out of its reach.

import ts from "typescript";

export interface BatteryUses {
  /** `setInterval` calls. */
  intervals: number;
  /** `requestAnimationFrame` calls that schedule the function they are in. */
  frameLoops: number;
  /** `refetchIntervalInBackground` set to anything but `false`. */
  backgroundPolls: number;
}

function calledName(node: ts.CallExpression): string | null {
  const callee = node.expression;
  if (ts.isIdentifier(callee)) return callee.text;
  return ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
}

/** The name a function is called by: its own, or the variable or property holding it. */
function functionName(node: ts.Node): string | null {
  if (!ts.isFunctionLike(node)) return null;
  if (node.name && ts.isIdentifier(node.name)) return node.name.text;
  let holder = node.parent;
  // `const tick = useCallback(() => …)` names the callback too.
  while (ts.isCallExpression(holder) || ts.isParenthesizedExpression(holder)) {
    holder = holder.parent;
  }
  if (
    !ts.isVariableDeclaration(holder) &&
    !ts.isPropertyDeclaration(holder) &&
    !ts.isPropertyAssignment(holder)
  ) {
    return null;
  }
  return ts.isIdentifier(holder.name) ? holder.name.text : null;
}

function callsItself(node: ts.CallExpression): boolean {
  const callback = node.arguments[0];
  if (callback === undefined) return false;
  const names = new Set<string>();
  for (let parent: ts.Node = node.parent; !ts.isSourceFile(parent); parent = parent.parent) {
    const name = functionName(parent);
    if (name !== null) names.add(name);
  }
  // Passed directly, as a method, or called from an inline callback.
  let found = false;
  const visit = (child: ts.Node): void => {
    if (ts.isIdentifier(child) && names.has(child.text)) found = true;
    else ts.forEachChild(child, visit);
  };
  visit(callback);
  return found;
}

/** Count the uses in one source file. */
export function batteryUses(fileName: string, source: string): BatteryUses {
  const uses: BatteryUses = { intervals: 0, frameLoops: 0, backgroundPolls: 0 };
  // Parsing is the slow part, and few files name any of these.
  if (!/setInterval|requestAnimationFrame|refetchIntervalInBackground/.test(source)) return uses;
  const file = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true);
  const visit = (node: ts.Node): void => {
    if (ts.isCallExpression(node)) {
      const name = calledName(node);
      if (name === "setInterval") uses.intervals += 1;
      if (name === "requestAnimationFrame" && callsItself(node)) uses.frameLoops += 1;
    }
    if (
      ts.isPropertyAssignment(node) &&
      node.name.getText(file) === "refetchIntervalInBackground" &&
      node.initializer.kind !== ts.SyntaxKind.FalseKeyword
    ) {
      uses.backgroundPolls += 1;
    }
    ts.forEachChild(node, visit);
  };
  visit(file);
  return uses;
}
