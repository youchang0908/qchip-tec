import React from 'react';
import './about.css';

const repository = 'https://github.com/youchang0908/qchip-tec';
const installCommand = 'irm https://cloud.youchang.space/install.ps1 | iex';

export function AboutPanel({version, children}) {
  const [copyMessage, setCopyMessage] = React.useState('');
  async function copyCommand(event) {
    const code = event.currentTarget.querySelector('code');
    try {
      await navigator.clipboard.writeText(installCommand);
      setCopyMessage('安装命令已复制');
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      setCopyMessage('命令已选中，请复制');
    }
  }
  return <div className="tec-about">
    <p className="tec-about-motto">温度，尽在掌握！</p>
    <p className="tec-about-intro">Qchip-TEC是一个由YC发起，由GPT大人实现的用于 Arroyo TEC 的 Windows 桌面温控软件。把实时读数、温度曲线、通道控制和日志放在同一个界面里，也可以通过云桥接远程查看和操作设备，美观性和易用性爆杀Arroyo原厂软件。赞美AI大人。</p>
    <dl className="tec-about-credits">
      <dt>Author:</dt><dd>Chang You（游畅）</dd>
      <dt>Co-author:</dt><dd>Codex</dd>
      <dt>contact me:</dt><dd><a href="mailto:youchang@pku.edu.cn">youchang@pku.edu.cn</a></dd>
      <dt>GitHub:</dt><dd><a href={repository} target="_blank" rel="noopener noreferrer">{repository}</a></dd>
    </dl>
    <p className="tec-about-install">PowerShell 一键安装命令</p>
    <button className="tec-about-command" type="button" onClick={copyCommand} aria-label="复制 PowerShell 一键安装命令">
      <code>{installCommand}</code>
    </button>
    {copyMessage && <small role="status">{copyMessage}</small>}
    <div className="tec-about-version"><span>当前版本</span> <strong>v{version}</strong></div>
    {children}
  </div>;
}
