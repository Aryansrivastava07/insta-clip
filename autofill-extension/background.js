chrome.action.onClicked.addListener(tab => {
  chrome.tabs.create({url: chrome.runtime.getURL("fill.html") + "?tab=" + tab.id});
});
