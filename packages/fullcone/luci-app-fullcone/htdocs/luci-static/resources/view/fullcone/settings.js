'use strict';
'require view';
'require rpc';
'require dom';
'require poll';

var status = rpc.declare({
	object: 'luci.fullcone',
	method: 'status',
	reject: true
});

var start = rpc.declare({
	object: 'luci.fullcone',
	method: 'start',
	params: [ 'ipv4', 'ipv6' ],
	reject: true
});

var readResult = rpc.declare({
	object: 'luci.fullcone',
	method: 'result',
	reject: true
});

var issues = {
	firewall_unavailable: _('The live firewall rules could not be read.'),
	module_unavailable: _('Kernel module is not loaded'),
	zone_layout: _('The firewall zone does not have the expected NAT and traffic policy chains.'),
	masquerade_position: _('No safe position before the masquerade rule was found.'),
	missing_rules: _('FullCone rules did not load. Check the system log.'),
	unexpected_rules: _('FullCone rules are incomplete or out of order. Check the system log.'),
	disabled_rules: _('FullCone rules are still loaded for this disabled address family.')
};

function readState() {
	return status().catch(function(error) { return { readError: error.message }; });
}

function familyField(title, input, state, legacyStatus) {
	var details = legacyStatus ? [ legacyStatus ] : [];
	if (state.active_zones.length)
		details.push(_('Zones with FullCone rules loaded (%s)').format(state.active_zones.join(', ')));
	if (state.error)
		details.push(issues[state.error] || _('Configured, but inactive'));
	for (var zone in (state.issues || {}))
		details.push(_('%s (%s)').format(zone, issues[state.issues[zone]] || _('Configured, but inactive')));

	if (!details.length) {
		if (!state.enabled)
			details.push(_('Disabled'));
		else if (!state.zones.length)
			details.push(_('Enabled, but no matching firewall zone uses masquerading for this address family.'));
		else
			details.push(_('Configured, but inactive'));
	}

	return E('div', { 'class': 'cbi-value' }, [
		E('label', { 'class': 'cbi-value-title', 'for': input.id }, title),
		E('div', { 'class': 'cbi-value-field' }, [ input ].concat(details.map(function(detail) {
			return E('p', { 'class': 'cbi-value-description' }, [ detail ]);
		})))
	]);
}

return view.extend({
	handleSave: null,
	handleSaveApply: null,
	handleReset: null,

	load: readState,

	render: function(state) {
		var writable = L.hasViewPermission();
		var ipv4 = E('input', { 'id': 'fullcone-ipv4', 'type': 'checkbox' });
		var ipv6 = E('input', { 'id': 'fullcone-ipv6', 'type': 'checkbox' });
		var fields = E('div', { 'class': 'cbi-section' });
		var feedback = E('div', { 'role': 'status', 'aria-live': 'polite' });
		var submittedId = null, submitMessage = '';
		var save = E('button', {
			'class': 'btn cbi-button cbi-button-apply', 'type': 'button', 'disabled': true, 'click': submit
		}, _('Save & Apply'));

		function waitForState(message) {
			ipv4.disabled = ipv6.disabled = save.disabled = true;
			save.classList.add('spinning');
			fields.hidden = true;
			dom.content(feedback, [ message ]);
		}

		function showState(current) {
			ipv4.checked = current.ipv4.enabled;
			ipv6.checked = current.ipv6.enabled;
			var rows = [], legacyStatus;
			if (current.legacy) {
				legacyStatus = current.legacy_active ? _('Previous IPv4 address and port range rules are loaded.') :
					_('Previous IPv4 address and port range rules are missing or incomplete.');
				rows.push(E('p', {}, _('Saving removes the previous IPv4 range rules. Select IPv4 to apply zone rules, or leave it off to disable IPv4 FullCone.')));
			}
			if (!current.loaded)
				rows.push(E('p', {}, _('Kernel module is not loaded')));
			rows.push(familyField(_('IPv4 FullCone NAT'), ipv4, current.ipv4, legacyStatus),
				familyField(_('IPv6 FullCone NAT'), ipv6, current.ipv6));
			dom.content(fields, rows);
			fields.hidden = false;
			ipv4.disabled = ipv6.disabled = save.disabled = !writable;
			save.classList.remove('spinning');
		}

		async function update(current) {
			if (current.readError || current.applying) {
				waitForState(current.readError ? [_('Could not read the current firewall state. Retrying.'), current.readError].join(' ') :
					_('Applying settings. Waiting for the firewall to finish reloading.'));
				poll.add(refresh, 2);
				return;
			}

			poll.remove(refresh);
			var last = current.last_apply, message = submitMessage, detail;
			if (!message && submittedId != null && last?.id !== submittedId)
				message = _('Could not confirm this request. The current firewall state is shown below.');
			if (!message && last && last.code !== 0) {
				message = _('The last apply failed. The current firewall state is shown below.');
				if (writable) {
					var result = await readResult().catch(function() { return null; });
					if (result?.id === last.id)
						detail = result.output;
				}
			}
			dom.content(feedback, detail ? [ E('p', {}, [ message ]),
				E('pre', { 'style': 'white-space: pre-wrap' }, [ detail ]) ] : [ message ]);
			submittedId = null;
			submitMessage = '';
			showState(current);
		}

		async function refresh() {
			return update(await readState());
		}

		async function submit() {
			waitForState(_('Applying settings. Waiting for the firewall to finish reloading.'));
			try {
				var result = await start(+ipv4.checked, +ipv6.checked);
				if (result.code === 0)
					submittedId = result.id;
				else
					submitMessage = [_('Could not apply the FullCone settings.'), result.output].join(' ');
			} catch (error) {
				submitMessage = _('Could not confirm this request. The current firewall state is shown below.');
			}
			await refresh();
		}

		update(state);

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, _('FullCone NAT')),
			E('div', { 'class': 'cbi-map-descr' },
				_('Apply FullCone NAT to UDP in firewall zones with masquerading enabled for the selected address family.')),
			feedback, fields,
			writable ? E('div', { 'class': 'cbi-page-actions' }, [ save ]) : ''
		]);
	}
});
