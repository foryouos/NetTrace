// NetTrace right-sidebar page for DeepSeek Harness.
// Registers a guide card in the right sidebar and renders the standalone
// NetTrace WebUI (served by the plugin's local HTTP backend) inside that tab.
window.__ModuleLoader__.load({
  id: 'dsh-nettrace',
  factory(require) {
    const React = require('react');
    const h = React.createElement;
    const TAB_ID = 'dsh-nettrace';
    const TAB_KIND = 'nettrace';
    const UI_URL = 'http://127.0.0.1:18765/';

    function NetTraceIcon({ size = 22, className } = {}) {
      return h('svg', {
        viewBox: '0 0 24 24', width: size, height: size, fill: 'none',
        'aria-hidden': true, className,
      },
      h('rect', {
        x: 3, y: 4.5, width: 18, height: 15, rx: 2.5,
        stroke: 'currentColor', strokeWidth: 1.6,
      }),
      h('path', {
        d: 'M7 9h4.2l1.8 4.2H17M7 14.5h2.6',
        stroke: 'currentColor', strokeWidth: 1.6,
        strokeLinecap: 'round', strokeLinejoin: 'round',
      }));
    }

    function NetTracePage(props) {
      const [loadKey, setLoadKey] = React.useState(0);
      const [failed, setFailed] = React.useState(false);
      const tabInfo = props.useTabInfo();
      const reload = React.useCallback(() => {
        setFailed(false);
        setLoadKey(key => key + 1);
      }, []);

      React.useEffect(() => {
        const actions = tabInfo?.tab?.actions;
        if (!actions || typeof actions.bindCommands !== 'function') return undefined;
        return actions.bindCommands({ refresh: reload });
      }, [tabInfo?.tab?.actions, reload]);

      const rootStyle = {
        display: 'flex', flex: '1 1 auto', flexDirection: 'column',
        height: '100%', minHeight: 0, minWidth: 0, background: '#fff',
      };
      if (failed) {
        return h('div', {
          style: {
            ...rootStyle, alignItems: 'center', justifyContent: 'center',
            gap: 10, padding: 24, color: '#4b5563', fontSize: 13, textAlign: 'center',
          },
        },
        h(NetTraceIcon, { size: 40 }),
        h('div', { style: { fontWeight: 600, fontSize: 14, color: '#1f2937' } }, 'NetTrace 页面暂时无法加载'),
        h('div', null, '请确认 NetTrace 服务正在运行（127.0.0.1:18765）。'),
        h('button', {
          type: 'button', onClick: reload,
          style: {
            padding: '6px 14px', borderRadius: 6, border: '1px solid #c9cdd4',
            background: '#fff', color: '#1f2937', cursor: 'pointer',
          },
        }, '重试'));
      }
      return h('div', { style: rootStyle },
        h('iframe', {
          key: loadKey,
          src: UI_URL,
          title: 'NetTrace 原理图链路透视',
          sandbox: 'allow-scripts allow-forms allow-same-origin allow-popups allow-popups-to-escape-sandbox',
          referrerPolicy: 'no-referrer',
          onLoad: () => setFailed(false),
          onError: () => setFailed(true),
          style: {
            display: 'flex', flex: '1 1 auto', width: '100%', height: '100%',
            minHeight: 0, border: 0, background: '#fff',
          },
        }));
    }

    return {
      inject: ['slots', 'sidebarRightTabs'],
      apply(ctx) {
        ctx.effect(() => ctx.sidebarRightTabs.register({
          id: TAB_ID,
          kind: TAB_KIND,
          title: () => 'NetTrace 原理图',
          guide: [{
            id: 'open',
            order: 35,
            title: () => 'NetTrace 原理图',
            description: () => '原理图引脚链路、GPIO 与 ERC 透视',
            icon: NetTraceIcon,
          }],
        }), 'dsh-nettrace.sidebar.tab');
        ctx.effect(() => ctx.slots.inject('sidebar.right.pane.tab', () => ctx.slots.register({
          name: 'sidebar.right.pane.tab',
          key: TAB_ID,
        }, NetTracePage)), 'dsh-nettrace.sidebar.body');
      },
    };
  },
});
