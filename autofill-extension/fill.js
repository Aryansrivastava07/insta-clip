async function fillApplication(draft, resume) {
  const canonical = address => {
    const url = new URL(address);
    return url.origin + url.pathname.replace(/\/$/, "");
  };
  if (location.protocol !== "https:" || !/^(job-boards|boards)\.greenhouse\.io$/.test(location.hostname) ||
      canonical(location.href) !== canonical(draft.posting)) {
    throw new Error("Open the exact Greenhouse posting saved in this draft.");
  }
  const clean = value => (value || "").toLowerCase().replace(/[\s*:]+/g, " ").trim();
  let filled = 0;
  const inputs = Array.from(document.querySelectorAll("input,select,textarea")).filter(el =>
    !el.disabled && !el.readOnly && (el.offsetWidth || el.offsetHeight));
  for (const field of draft.fields) {
    if (!field.value) continue;
    const el = inputs.find(input => (field.name && [input.name, input.id].includes(field.name)) ||
      Array.from(input.labels || []).some(label => clean(label.textContent) === clean(field.label)));
    if (!el || el.value || !["text","email","tel","url","number","textarea","select-one"].includes(el.type)) continue;
    let value = field.value;
    if (el.tagName === "SELECT") {
      const option = Array.from(el.options).find(o => clean(o.textContent) === clean(value));
      if (!option) continue;
      value = option.value;
    }
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
    el.dispatchEvent(new Event("input", {bubbles:true}));
    el.dispatchEvent(new Event("change", {bubbles:true}));
    filled++;
  }
  if (resume) {
    const el = Array.from(document.querySelectorAll('input[type="file"]')).find(input =>
      /resume/i.test(input.name + " " + input.id) && !input.disabled && !input.files.length);
    if (el) {
      const blob = await (await fetch(resume.data)).blob();
      const transfer = new DataTransfer();
      transfer.items.add(new File([blob], resume.name, {type:blob.type}));
      el.files = transfer.files;
      el.dispatchEvent(new Event("change", {bubbles:true}));
      filled++;
    }
  }
  return filled;
}

document.getElementById("form").onsubmit = async e => {
  e.preventDefault();
  const result = document.getElementById("result");
  try {
    const draft = JSON.parse(await document.getElementById("draft").files[0].text());
    const file = document.getElementById("resume").files[0];
    const resume = file && {name:file.name, data:await new Promise((resolve,reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = reject;
      reader.readAsDataURL(file);
    })};
    const tabId = Number(new URLSearchParams(location.search).get("tab"));
    const [out] = await chrome.scripting.executeScript({target:{tabId},func:fillApplication,args:[draft,resume || null]});
    if (typeof out.result !== "number") throw new Error("Open the matching Greenhouse posting and try again.");
    result.textContent = out.result + " fields filled. Review the employer form, complete any remaining questions and submit there.";
    await chrome.tabs.update(tabId,{active:true});
  } catch (err) { result.textContent = err.message || "Could not fill this application."; }
};
