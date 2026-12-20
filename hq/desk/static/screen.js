"use strict";
// Reading a Claude Code screen. Its input box is a ❯ at column 0 between two rules, with only the status lines
// below it; wrapped and extra prompt lines are indented two spaces. A menu, a question, a permission prompt or a
// panel (/model, /mcp, /status) replaces the box, and then typed words are hotkeys or lost and Enter picks an
// option. Plain functions over the screen's lines, so tests run them under Node.

const RULE=/^[─━]{20,}(?: .+ [─━]+)?$/;
const BOX_TAIL=8;                               // status lines Claude shows under the box (path, mode, hints)

// The input box on a screen (top to bottom, one string per row), or null when Claude shows something else.
// row: the ❯ line; text: what is typed, wrapped lines joined (a dim placeholder is the caller's to discount).
function claudeBox(lines){
  let end=lines.length;
  while(end>0&&!lines[end-1].trim())end--;
  for(let i=end-1;i>=Math.max(0,end-BOX_TAIL);i--){
    if(!RULE.test(lines[i].trimEnd()))continue;
    let j=i-1;
    while(j>0&&lines[j].startsWith("  "))j--;
    if(j<1||!/^❯(?:[  ]|$)/.test(lines[j])||!RULE.test(lines[j-1].trimEnd()))return null;
    const text=[lines[j].slice(2),...lines.slice(j+1,i).map(l=>l.slice(2))].map(l=>l.trim()).filter(Boolean).join(" ");
    return {row:j,text};
  }
  return null;
}

if(typeof module!=="undefined")module.exports={claudeBox};
