"""Prometheus rule export for canonical, non-overlapping edge request counters."""
import json


def prometheus_rules(cfg):
    groups = []
    for service, slo in cfg.services.items():
        labels = f'service={json.dumps(service)},source={json.dumps(slo.measured_at)}'
        excluded = []
        for rule in cfg.exclusions:
            if rule.enabled:
                excluded += [f'{key}!={json.dumps(str(value))}' for key,value in rule.metric.get('subtract_labels',{}).items()]
        selector = '{' + ','.join([labels,*excluded]) + '}'
        prefix = 'chabagan:' + service.replace('-','_')
        rules = []
        if slo.budgeting_method == 'timeslices':
            total_1m = f'sum(increase(http_requests_total{selector}[1m]))'
            errors_1m = f'sum(increase(http_requests_errors_total{selector}[1m]))'
            rules.append({'record':prefix+':bad_slice',
                          'expr':f'({errors_1m} / {total_1m} > bool {slo.allowed_error_rate:.12g}) and ({total_1m} >= {cfg.detection.min_requests_for_burn})'})
        windows = sorted({w for t in cfg.ladder for w in (t.long,t.short)})
        for window in windows:
            total = f'sum(increase(http_requests_total{selector}[{window}]))'
            errors = f'sum(increase(http_requests_errors_total{selector}[{window}]))'
            burn = f'avg_over_time({prefix}:bad_slice[{window}]) / {slo.allowed_error_rate:.12g}' if slo.budgeting_method == 'timeslices' else f'({errors} / {total}) / {slo.allowed_error_rate:.12g}'
            rules += [{'record':prefix+':requests_'+window,'expr':total},
                      {'record':prefix+':burn_'+window,'expr':burn}]
        for tier in cfg.ladder:
            expr = f'({prefix}:burn_{tier.long} > {tier.factor}) and ({prefix}:burn_{tier.short} > {tier.factor}) and ({prefix}:requests_{tier.short} >= {cfg.detection.min_requests_for_burn})'
            rules.append({'alert':service.replace('-','_')+'_BurnTier'+str(tier.tier),'expr':expr,'for':'0m',
                          'labels':{'service':service,'action':tier.action,'tier':str(tier.tier)},
                          'annotations':{'summary':f'{service}: both {tier.long} and {tier.short} exceed {tier.factor}x burn'}})
        rules.append({'alert':service.replace('-','_')+'_TelemetryMissing',
                      'expr':f'absent_over_time(http_requests_total{{{labels}}}[5m])','for':'0m',
                      'labels':{'service':service,'action':'ticket'},'annotations':{'summary':'No edge samples; do not interpret as recovery'}})
        groups.append({'name':service+'-slo','rules':rules})
    return {'groups':groups}
