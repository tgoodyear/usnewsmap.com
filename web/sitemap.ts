import { createHash } from "node:crypto";
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";
import ts from "typescript";

/** Hash source content, not emitted chunks, timestamps, or asset filenames. */
export function pageFingerprint(root: string, entry: string): string {
  const sources = new Map<string, string>();
  const visit = (file: string) => {
    if (sources.has(file)) return;
    const source = readFileSync(file, "utf8");
    sources.set(file, source);
    if (!/\.[jt]sx?$/.test(file)) return;
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
    sources.set(file, ts.createPrinter({ removeComments: true }).printFile(tree));
    const walk = (node: ts.Node) => {
      let specifier: string | undefined;
      if (ts.isImportDeclaration(node) && !node.importClause?.isTypeOnly && ts.isStringLiteral(node.moduleSpecifier)) {
        specifier = node.moduleSpecifier.text;
      } else if (
        ts.isExportDeclaration(node) &&
        !node.isTypeOnly &&
        node.moduleSpecifier &&
        ts.isStringLiteral(node.moduleSpecifier)
      ) {
        specifier = node.moduleSpecifier.text;
      } else if (
        ts.isCallExpression(node) &&
        node.expression.kind === ts.SyntaxKind.ImportKeyword &&
        node.arguments[0] &&
        ts.isStringLiteral(node.arguments[0])
      ) {
        specifier = node.arguments[0].text;
      }
      if (specifier?.startsWith(".")) {
        const path = resolve(dirname(file), specifier.split("?")[0]!);
        const dependency = [
          path,
          `${path}.tsx`,
          `${path}.ts`,
          `${path}.jsx`,
          `${path}.js`,
          `${path}/index.tsx`,
          `${path}/index.ts`,
        ].find((candidate) => existsSync(candidate) && statSync(candidate).isFile());
        if (!dependency) throw new Error(`Missing sitemap content source: ${path}`);
        visit(dependency);
      }
      ts.forEachChild(node, walk);
    };
    walk(tree);
  };
  visit(resolve(root, entry));
  visit(resolve(root, "index.html"));
  const hash = createHash("sha256");
  // Relative names make Docker (/web) and local builds equivalent.
  for (const [file, text] of [...sources].sort(([a], [b]) => a.localeCompare(b))) {
    hash.update(relative(root, file)).update("\0").update(text).update("\0");
  }
  return hash.digest("hex");
}

type BlogPost = { date: string; description: string; slug: string; title: string };

/** A posts.json entry as text that doesn't depend on its key order or spacing. */
function entryText(post: BlogPost): string {
  return JSON.stringify(Object.fromEntries(Object.entries(post).sort(([a], [b]) => a.localeCompare(b))));
}

/**
 * The blog's fingerprints: `/blog` follows the list in `src/blog/posts.json`
 * (each entry, in the file's order), and `/blog/<slug>` follows only that
 * post's own source, its entry and `src/blog/posts/<slug>.mdx`. A new post
 * changes the list, not the other posts.
 */
export function blogFingerprints(root: string): Record<string, string> {
  const { posts } = JSON.parse(readFileSync(resolve(root, "src/blog/posts.json"), "utf8")) as {
    posts: BlogPost[];
  };
  const digest = (...parts: string[]) => {
    const hash = createHash("sha256");
    for (const part of parts) hash.update(part).update("\0");
    return hash.digest("hex");
  };
  const pages: Record<string, string> = { "/blog": digest(...posts.map(entryText)) };
  for (const post of posts) {
    const text = readFileSync(resolve(root, "src/blog/posts", `${post.slug}.mdx`), "utf8");
    pages[`/blog/${post.slug}`] = digest(entryText(post), text);
  }
  return pages;
}
