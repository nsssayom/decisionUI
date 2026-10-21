<script lang="ts">
  import { onMount } from 'svelte';
  import { app } from './lib/app.svelte';
  import { CORE, EXT, QLABEL } from './lib/types';
  import Header from './components/Header.svelte';
  import InputCard from './components/InputCard.svelte';
  import QuestionCard from './components/QuestionCard.svelte';
  import RunBar from './components/RunBar.svelte';
  import Drawer from './components/Drawer.svelte';
  import HistorySidebar from './components/HistorySidebar.svelte';
  import Icon from './components/Icon.svelte';
  import SignIn from './components/SignIn.svelte';
  import { session, type Phase } from './lib/session.svelte';

  onMount(() => void app.init());

  // signing in after the page loaded fetches what the first, refused calls could not; signing out clears the screen
  let prev: Phase = 'loading';
  $effect(() => {
    const p = session.phase;
    if (p === 'in' && (prev === 'out' || prev === 'expired')) void app.refreshEndpoints();
    if (p === 'out' && prev === 'in') app.reset();
    prev = p;
  });

  // the sidebar pushes the page aside on wide screens (and collapses by itself on narrow ones)
  $effect(() => {
    document.documentElement.style.setProperty('--hist', app.historyOpen && app.wide ? 'var(--hist-w)' : '0px');
  });

  function onkey(e: KeyboardEvent) {
    if (session.gated) return;
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      e.preventDefault();
      void app.run();
    }
  }
</script>

<svelte:window onkeydown={onkey} onresize={() => app.setWidth(innerWidth)} />

{#if session.phase === 'loading'}
  <!-- asking the server who this is -->
{:else if session.gated}
  <SignIn />
{:else}
<Header />

<main>
  <InputCard />

  <section class="questions" aria-label="Questions">
    {#each app.doc.questions as q (q.id)}
      <QuestionCard {q} />
    {/each}
  </section>

  <div class="add" role="group" aria-label="Add a question">
    {#each app.caps.ext ? [...CORE, ...EXT] : CORE as t}
      <button onclick={() => app.addQuestion(t)}><Icon name={t} size={15} />{QLABEL[t]}</button>
    {/each}
  </div>
</main>

<RunBar />
<HistorySidebar />
<Drawer />

{#if app.toastText}
  <div class="toast" role="status">{app.toastText}</div>
{/if}
{/if}

<style>
  main {
    margin: 0 auto;
    padding: 20px 20px 150px;
    width: min(720px, calc(100% - var(--hist, 0px)));
    position: relative;
    left: calc(var(--hist, 0px) / -2); /* centred in the space the sidebar leaves */
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .questions { display: flex; flex-direction: column; gap: 14px; }
  .add { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; padding-top: 4px; }
  .add button {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 7px 13px; border-radius: 99px; color: var(--ink-2);
    border: 1px solid var(--line); background: var(--surface); font-size: 13.5px;
    transition: border-color 0.15s, color 0.15s, background 0.15s;
  }
  .add button:hover { border-color: var(--line-strong); color: var(--ink); background: var(--sunken); }
  .toast {
    position: fixed; left: 50%; top: 68px; transform: translateX(-50%); z-index: 60;
    background: var(--ink); color: var(--bg); padding: 8px 16px; border-radius: 99px; font-size: 13.5px; box-shadow: var(--shadow-pop);
    max-width: calc(100vw - 32px);
  }
</style>
