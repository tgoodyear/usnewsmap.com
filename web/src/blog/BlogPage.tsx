import { createElement, useEffect, useState, type ComponentType, type ReactNode } from "react";
import { Brand } from "../components/Brand";
import { TITLES } from "../route";
import { longDate, postPath, POSTS, type Post } from "./posts";

// Each post's text is its own chunk, loaded when the post is opened.
const bodies = import.meta.glob<{ default: ComponentType }>("./posts/*.mdx");

/** A post's text, once its chunk has loaded. */
function Body({ post }: { post: Post }) {
  const [text, setText] = useState<ReactNode>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let current = true;
    const load = bodies[`./posts/${post.slug}.mdx`];
    (load ? load() : Promise.reject(new Error(`no posts/${post.slug}.mdx`))).then(
      (module) => current && setText(createElement(module.default)),
      () => current && setFailed(true),
    );
    return () => {
      current = false;
    };
  }, [post]);
  if (failed) return <p role="alert">This post could not be loaded. Please try again.</p>;
  return text ?? <p role="status">Loading…</p>;
}

function Footer() {
  return (
    <footer className="credits">
      <a href="/">Search</a> · <a href="/blog">Blog</a> · <a href="/datasets">Dataset details</a> ·{" "}
      <a href="/credits">OCR credits</a> · <a href="/privacy">Privacy</a>
    </footer>
  );
}

/** `/blog`: the posts, newest first. `/blog/<slug>`: one post. */
export default function BlogPage({ post }: { post: Post | null }) {
  useEffect(() => {
    document.title = post ? `${post.title} · US News Map` : TITLES.blog;
  }, [post]);
  return (
    <div className="app privacy-page">
      <header className="topbar">
        <Brand />
      </header>
      {post ? (
        <main className="privacy blog-post">
          <p className="blog-back">
            <a href="/blog">Blog</a>
          </p>
          <h1>{post.title}</h1>
          <p className="privacy-updated">
            <time dateTime={post.date}>{longDate(post.date)}</time>
          </p>
          <Body post={post} />
        </main>
      ) : (
        <main className="privacy">
          <h1>Blog</h1>
          <p>
            A weekly account of the work behind the search: reading the scans again, the volunteers&apos; computers that
            do much of it, and what each change did to what a search finds.
          </p>
          <ul className="blog-list">
            {POSTS.map((entry) => (
              <li key={entry.slug}>
                <a href={postPath(entry)}>{entry.title}</a>
                <time dateTime={entry.date}>{longDate(entry.date)}</time>
                <p>{entry.description}</p>
              </li>
            ))}
          </ul>
        </main>
      )}
      <Footer />
    </div>
  );
}
