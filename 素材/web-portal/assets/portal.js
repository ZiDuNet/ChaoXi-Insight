// 复制话术：按钮只做一件事，复制成功后把文案改成「已复制」，2 秒后还原
document.querySelectorAll("[data-copy]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const target = document.getElementById(btn.dataset.copy);
    if (!target) return;
    try {
      await navigator.clipboard.writeText(target.innerText.trim());
    } catch (err) {
      return;
    }
    const label = btn.textContent;
    btn.textContent = "已复制";
    btn.dataset.done = "1";
    setTimeout(() => {
      btn.textContent = label;
      delete btn.dataset.done;
    }, 2000);
  });
});